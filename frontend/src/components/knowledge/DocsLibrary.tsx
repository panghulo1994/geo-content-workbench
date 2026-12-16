import { useState } from 'react';
import { useKbDocs, fetcher, type KbDoc } from '../../api/fetcher';
import {
  BookOpen,
  Search,
  FileText,
  Trash2,
  RefreshCw,
} from 'lucide-react';
import { toast } from 'sonner';

const INDUSTRY_TABS = [
  { id: 'all', label: '全部文档' },
  { id: 'AI科技', label: 'AI新闻' },
  { id: '金融', label: '金融' },
  { id: '法律', label: '法律' },
];

export default function DocsLibrary() {
  const { data: docs, isLoading, mutate } = useKbDocs();
  const [selectedIndustry, setSelectedIndustry] = useState('all');
  const [searchFilter, setSearchFilter] = useState('');

  const docList: KbDoc[] = Array.isArray(docs) ? docs : [];

  const filteredDocs = docList.filter((doc) => {
    const matchesIndustry =
      selectedIndustry === 'all' ||
      doc.industry === selectedIndustry ||
      doc.path.includes(selectedIndustry);

    const q = searchFilter.toLowerCase().trim();
    const matchesSearch =
      !q ||
      doc.title.toLowerCase().includes(q) ||
      doc.path.toLowerCase().includes(q) ||
      (doc.tags && doc.tags.some((t) => t.toLowerCase().includes(q)));

    return matchesIndustry && matchesSearch;
  });

  const handleDeleteDoc = async (docPath: string, profileId?: string) => {
    if (!confirm(`确定要从知识库删除文档 ${docPath} 吗？`)) return;
    try {
      await fetcher(`/api/kb/docs/${encodeURIComponent(docPath)}${profileId ? `?profile_id=${encodeURIComponent(profileId)}` : ''}`, {
        method: 'DELETE',
      });
      toast.success('已从资料库中移除文档');
      await mutate();
    } catch (err: unknown) {
      toast.error(err instanceof Error ? err.message : '删除失败');
    }
  };

  return (
    <div className="space-y-6">
      {/* 顶部控制与搜索 */}
      <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-3">
        <div className="flex flex-wrap items-center gap-1.5 rounded-xl border border-brand-ink/6 bg-brand-canvas p-1">
          {INDUSTRY_TABS.map((tab) => (
            <button
              key={tab.id}
              onClick={() => setSelectedIndustry(tab.id)}
              className={`rounded-lg px-3 py-1.5 text-xs font-bold transition-all ${
                selectedIndustry === tab.id
                  ? 'bg-brand-surface text-brand-primary shadow-xs'
                  : 'text-brand-tertiary hover:text-brand-primary'
              }`}
            >
              {tab.label}
            </button>
          ))}
        </div>

        <div className="flex items-center gap-2">
          <div className="relative flex-1 sm:w-64">
            <Search
              size={14}
              className="pointer-events-none absolute left-3 top-1/2 -translate-y-1/2 text-brand-tertiary"
            />
            <input
              type="text"
              value={searchFilter}
              onChange={(e) => setSearchFilter(e.target.value)}
              placeholder="在资料库中筛选..."
              className="w-full rounded-xl border border-brand-ink/10 bg-brand-surface py-1.5 pl-8 pr-3 text-xs text-brand-primary placeholder:text-brand-tertiary focus:border-brand-teal focus:outline-none"
            />
          </div>

          <button
            onClick={() => mutate()}
            disabled={isLoading}
            className="flex h-8 w-8 items-center justify-center rounded-lg border border-brand-ink/6 text-brand-tertiary hover:bg-brand-elevated hover:text-brand-primary shrink-0"
            title="刷新资料库"
          >
            <RefreshCw size={13} className={isLoading ? 'animate-spin' : ''} />
          </button>
        </div>
      </div>

      {/* 文档卡片网格 */}
      <div className="rounded-[22px] border border-brand-ink/5 bg-brand-surface p-6 shadow-[0_8px_30px_rgba(0,0,0,0.02)]">
        <div className="mb-4 flex items-center justify-between">
          <div className="flex items-center gap-2">
            <BookOpen size={16} className="text-brand-teal" />
            <h3 className="text-sm font-bold text-brand-primary">已入库正规资料库</h3>
          </div>
          <span className="text-xs text-brand-tertiary">
            共 <span className="font-bold text-brand-primary">{filteredDocs.length}</span> 篇已入库文档
          </span>
        </div>

        {isLoading ? (
          <div className="py-16 text-center text-xs text-brand-tertiary">正在加载资料库文档...</div>
        ) : filteredDocs.length === 0 ? (
          <div className="flex flex-col items-center justify-center py-16 text-center">
            <div className="flex h-12 w-12 items-center justify-center rounded-2xl bg-brand-canvas text-brand-tertiary mb-3">
              <FileText size={20} />
            </div>
            <p className="text-xs font-medium text-brand-secondary">未找到匹配的入库文档</p>
            <p className="mt-1 text-[11px] text-brand-tertiary">可通过流水线将处理完成的文件确认入库</p>
          </div>
        ) : (
          <div className="grid gap-3 sm:grid-cols-2">
            {filteredDocs.map((doc, idx) => (
              <div
                key={idx}
                className="group flex flex-col justify-between rounded-2xl border border-brand-ink/6 bg-brand-canvas/30 p-4 transition-all hover:bg-brand-canvas/70 hover:border-brand-ink/12"
              >
                <div className="space-y-2">
                  <div className="flex items-center justify-between gap-2">
                    <span className="rounded bg-brand-surface px-1.5 py-0.5 text-[10px] font-bold text-brand-teal border border-brand-ink/5">
                      {doc.industry === 'AI科技' ? 'AI新闻' : doc.industry || '通用'}
                    </span>
                    <span className="text-[10px] text-brand-tertiary font-mono">
                      {doc.updated || doc.updated_at || (doc.index_status === 'indexed' ? '已索引' : '已入库')}
                    </span>
                  </div>

                  <h4
                    className="line-clamp-2 text-xs font-bold text-brand-primary group-hover:text-brand-teal transition-colors"
                    title={doc.title}
                  >
                    {doc.title || doc.path}
                  </h4>

                  <p className="text-[11px] font-mono text-brand-tertiary truncate">
                    {doc.path}
                  </p>

                  {doc.tags && doc.tags.length > 0 && (
                    <div className="flex flex-wrap gap-1 pt-1">
                      {doc.tags.slice(0, 3).map((tag, tIdx) => (
                        <span
                          key={tIdx}
                          className="rounded bg-brand-surface px-1.5 py-0.5 text-[9px] text-brand-secondary"
                        >
                          #{tag}
                        </span>
                      ))}
                    </div>
                  )}
                </div>

                <div className="mt-3 flex items-center justify-between border-t border-brand-ink/5 pt-2 text-[11px]">
                  <span className="text-brand-tertiary">
                    {doc.size ? `${(doc.size / 1024).toFixed(1)} KB` : '标准 Markdown'}
                  </span>
                  <button
                    onClick={() => handleDeleteDoc(doc.path, doc.profile_id)}
                    className="text-brand-tertiary hover:text-red-500 opacity-0 group-hover:opacity-100 transition-opacity"
                    title="从资料库删除"
                  >
                    <Trash2 size={13} />
                  </button>
                </div>
              </div>
            ))}
          </div>
        )}
      </div>
    </div>
  );
}
