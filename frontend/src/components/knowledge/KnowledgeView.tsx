import { useRef, useState } from 'react';
import { KNOWLEDGE_PACKS } from '../../utils/profileOptions';
import {
  BookOpen,
  RefreshCw,
  Cpu,
  FileText,
  AlertCircle,
  Search,
  Layers,
  Sparkles,
  Settings,
  ArrowRight,
  UploadCloud,
} from 'lucide-react';
import clsx from 'clsx';
import {
  fetcher,
  useKbHealth,
  useKbDashboard,
  useKbDocs,
  type KbRetrieveResult,
} from '../../api/fetcher';
import Button from '../ui/Button';
import Badge from '../ui/Badge';
import MetricCard from '../ui/MetricCard';
import FileUpload from './FileUpload';
import ProcessPipeline from './ProcessPipeline';
import DocsLibrary from './DocsLibrary';
import FilePreviewDrawer from './FilePreviewDrawer';
import ChatAssistant from './ChatAssistant';
import KbSettings from './KbSettings';
import { toast } from 'sonner';

const TABS = [
  { id: 'dashboard', label: '工作台看板', icon: Layers },
  { id: 'upload', label: '文件上传', icon: UploadCloud },
  { id: 'pipeline', label: 'AI 流水线', icon: Cpu },
  { id: 'docs', label: '资料库', icon: BookOpen },
  { id: 'settings', label: '模型设置', icon: Settings },
];

export default function KnowledgeView() {
  const { data: health, isLoading: healthLoading } = useKbHealth();
  const { data: dashboard, isLoading: dashLoading, mutate: mutateDash } = useKbDashboard();
  const { data: docs, isLoading: docsLoading, mutate: mutateDocs } = useKbDocs();

  const [activeTab, setActiveTab] = useState('dashboard');
  const [searchQuery, setSearchQuery] = useState('');
  const [searchProfile, setSearchProfile] = useState('general');
  const [searchResults, setSearchResults] = useState<KbRetrieveResult | null>(null);
  const [searching, setSearching] = useState(false);
  const [reindexing, setReindexing] = useState(false);
  const searchSequence = useRef(0);

  // 文件预览 Drawer 状态
  const [previewFileId, setPreviewFileId] = useState<string | null>(null);
  const [drawerOpen, setDrawerOpen] = useState(false);

  const isOnline = health?.ok === true;

  const handleOpenPreview = (fileId: string) => {
    setPreviewFileId(fileId);
    setDrawerOpen(true);
  };

  const handleSearch = async () => {
    const q = searchQuery.trim();
    if (!q) return;
    const sequence = ++searchSequence.current;
    setSearching(true);
    try {
      const result = (await fetcher(
        `/api/kb/retrieve?query=${encodeURIComponent(q)}&limit=8&profile_id=${encodeURIComponent(searchProfile)}`,
      )) as KbRetrieveResult;
      if (sequence === searchSequence.current) setSearchResults(result);
    } catch {
      if (sequence === searchSequence.current) toast.error('检索失败，请检查知识库服务是否在线');
    } finally {
      if (sequence === searchSequence.current) setSearching(false);
    }
  };

  const handleReindex = async () => {
    setReindexing(true);
    try {
      await fetcher('/api/kb/reindex', { method: 'POST', body: '{}' });
      toast.success('向量数据库与关键词索引已全量重建！');
      await mutateDash();
      await mutateDocs();
    } catch {
      toast.error('重建索引失败');
    } finally {
      setReindexing(false);
    }
  };

  if (healthLoading || dashLoading) {
    return <div className="py-20 text-center text-brand-tertiary">加载知识库状态中...</div>;
  }

  return (
    <div className="absolute inset-0 overflow-y-auto custom-scrollbar">
      <div className="mx-auto flex max-w-[1080px] flex-col gap-6 p-6 lg:p-8">
        {/* 页面顶栏 */}
        <div className="flex flex-col md:flex-row md:items-center justify-between gap-4">
          <div>
            <div className="flex items-center gap-2.5">
              <h2 className="text-2xl font-extrabold tracking-tight text-brand-primary">
                知识中台
              </h2>
              <Badge tone={isOnline ? 'success' : 'danger'} dot pulse={isOnline}>
                {isOnline ? '资料与关键词检索在线' : '离线'}
              </Badge>
            </div>
            <p className="mt-1 text-[13px] leading-relaxed text-brand-secondary">
              权威知识库、行业案例库、AI识别整理质检流水线与 RAG 智能对话引擎。
            </p>
          </div>

          <div className="flex items-center gap-2">
            <Button
              variant="secondary"
              size="md"
              loading={reindexing}
              disabled={!isOnline}
              onClick={handleReindex}
            >
              <RefreshCw size={14} className="mr-1" />
              重建向量索引
            </Button>
            <button
              onClick={() => {
                mutateDash();
                mutateDocs();
              }}
              className="flex h-10 w-10 items-center justify-center rounded-xl border border-brand-ink/6 bg-brand-surface text-brand-tertiary hover:bg-brand-elevated hover:text-brand-primary"
              title="刷新数据"
            >
              <RefreshCw size={14} />
            </button>
          </div>
        </div>

        {/* 4 大核心指标卡片 (Tremor 风格极简平铺 KPI 栏) */}
        <div className="grid gap-3.5 sm:grid-cols-2 lg:grid-cols-4">
          <MetricCard
            title="已入库正规文档"
            value={`${dashboard?.total_docs ?? 0} 篇`}
            subtext="专业资料与实务专著"
            status="success"
            statusLabel="已归档"
          />
          <MetricCard
            title="待处理/待确认"
            value={`${dashboard?.pending_files ?? 0} 份`}
            subtext="AI 识别提取流水线中"
            status={(dashboard?.pending_files ?? 0) > 0 ? 'warning' : 'neutral'}
            statusLabel={(dashboard?.pending_files ?? 0) > 0 ? '待确认' : '处理完毕'}
          />
          <MetricCard
            title="向量索引"
            value={dashboard?.index_status ?? '未建立'}
            subtext="已入库资料可按知识库进行关键词检索"
            status="neutral"
            statusLabel="以实际索引状态为准"
          />
          <MetricCard
            title="上传总归档"
            value={`${dashboard?.total_files ?? 0} 件`}
            subtext="全量凭证与底稿仓储"
            status="neutral"
            statusLabel="完整归档"
          />
        </div>

        {/* Tab 导航栏 (Linear 风格微型胶囊控制器) */}
        <div className="border-b border-slate-200/80 pb-1 dark:border-slate-800">
          <div className="flex gap-1.5 overflow-x-auto pb-1.5 scrollbar-none">
            {TABS.map((tab) => {
              const Icon = tab.icon;
              const isActive = activeTab === tab.id;
              return (
                <button
                  key={tab.id}
                  onClick={() => setActiveTab(tab.id)}
                  className={clsx(
                    'flex items-center gap-2 rounded-xl px-3.5 py-2 text-xs font-semibold transition-all whitespace-nowrap active:scale-[0.98]',
                    isActive
                      ? 'bg-slate-900 text-white shadow-2xs dark:bg-slate-100 dark:text-slate-900'
                      : 'text-slate-600 hover:bg-slate-100 hover:text-slate-900 dark:text-slate-400 dark:hover:bg-slate-800',
                  )}
                >
                  <Icon size={14} />
                  <span>{tab.label}</span>
                </button>
              );
            })}
          </div>
        </div>

        {/* Tab 内容区 */}
        <div className="pt-2">
          {/* 1. 工作台看板（升级版） */}
          {activeTab === 'dashboard' && (
            <div className="space-y-6">
              {/* 下一步智能建议卡片 */}
              <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-4 rounded-[22px] border border-brand-teal/20 bg-brand-tealSubtle/40 p-5">
                <div className="flex items-start gap-3">
                  <div className="flex h-9 w-9 shrink-0 items-center justify-center rounded-xl bg-brand-teal text-white">
                    <Sparkles size={18} />
                  </div>
                  <div>
                    <h4 className="text-xs font-bold text-brand-primary">
                      {dashboard?.next_step_suggestion?.label || '知识库智能调度建议'}
                    </h4>
                    <p className="mt-0.5 text-xs text-brand-secondary leading-relaxed">
                      {dashboard?.next_step_suggestion?.description ||
                        (dashboard?.pending_files && dashboard.pending_files > 0
                          ? `当前有 ${dashboard.pending_files} 份文件待处理或待确认，建议进入“AI 流水线”完成质检与入库。`
                          : '资料服务在线。可上传企业材料或按知识包检索；向量检索是否可用，以上方索引状态和实际检索结果为准。')}
                    </p>
                  </div>
                </div>

                <Button
                  variant="primary"
                  size="sm"
                  onClick={() => {
                    if (dashboard?.pending_files && dashboard.pending_files > 0) {
                      setActiveTab('pipeline');
                    } else {
                      setActiveTab('upload');
                    }
                  }}
                  className="shrink-0"
                >
                  立即前往 <ArrowRight size={13} className="ml-1" />
                </Button>
              </div>

              {/* 知识全文检索区 */}
              <div className="rounded-[22px] border border-brand-ink/5 bg-brand-surface p-6 shadow-[0_8px_30px_rgba(0,0,0,0.02)]">
                <h3 className="mb-4 text-sm font-bold text-brand-primary">知识库检索</h3>
                <select aria-label="检索知识库" value={searchProfile} onChange={(e) => { searchSequence.current++; setSearchProfile(e.target.value); setSearchResults(null); setSearching(false); }} className="mb-3 rounded-lg border border-brand-ink/10 bg-brand-surface p-2 text-xs">
                  {KNOWLEDGE_PACKS.map(pack => <option key={pack.id} value={pack.id}>{pack.label}</option>)}
                </select>
                <div className="flex gap-3">
                  <div className="relative flex-1">
                    <Search
                      size={16}
                      className="pointer-events-none absolute left-3.5 top-1/2 -translate-y-1/2 text-brand-faint"
                    />
                    <input
                      type="text"
                      value={searchQuery}
                      onChange={(e) => setSearchQuery(e.target.value)}
                      onKeyDown={(e) => e.key === 'Enter' && handleSearch()}
                      placeholder="输入关键词检索企业资料、产品服务、案例..."
                      className="w-full rounded-xl border border-brand-ink/10 bg-brand-canvas py-3 pl-10 pr-4 text-xs text-brand-primary outline-none placeholder:text-brand-faint focus:border-brand-teal"
                    />
                  </div>
                  <Button
                    variant="primary"
                    size="md"
                    onClick={handleSearch}
                    loading={searching}
                    disabled={!searchQuery.trim()}
                  >
                    检索
                  </Button>
                </div>

                {/* 检索结果 */}
                {searchResults && (
                  <div className="mt-5">
                    <p className="mb-3 text-[12px] font-semibold text-brand-tertiary">
                      找到 {searchResults.count} 条相关结果
                    </p>
                    {searchResults.results.length === 0 ? (
                      <p className="py-6 text-center text-xs text-brand-tertiary">未找到匹配内容</p>
                    ) : (
                      <div className="flex flex-col gap-2">
                        {searchResults.results.map((item, idx) => (
                          <details
                            key={idx}
                            className="group overflow-hidden rounded-xl border border-brand-ink/6 bg-brand-canvas/30"
                          >
                            <summary className="flex cursor-pointer select-none items-center justify-between px-4 py-3 hover:bg-brand-canvas/70">
                              <div className="min-w-0 flex-1">
                                <strong className="block truncate text-xs font-semibold text-brand-primary">
                                  {item.title}
                                </strong>
                                <span className="mt-0.5 flex items-center gap-2 text-[11px] text-brand-tertiary">
                                  <span className="truncate">{item.source_path}</span>
                                  <span
                                    className={clsx(
                                      'rounded-full px-1.5 py-0.5 text-[10px] font-semibold',
                                      item.method === 'vector'
                                        ? 'bg-brand-tealSubtle text-brand-teal'
                                        : 'bg-brand-ink/5 text-brand-secondary',
                                    )}
                                  >
                                    {item.method === 'vector' ? '向量匹配' : '关键词'}
                                  </span>
                                </span>
                              </div>
                              <span className="ml-3 flex-none text-xs font-bold text-brand-teal font-mono">
                                {item.relevance_score}分
                              </span>
                            </summary>
                            <div className="border-t border-brand-ink/6 px-4 py-3 bg-brand-surface">
                              <p className="whitespace-pre-wrap text-xs leading-relaxed text-brand-secondary">
                                {item.content_snippet}
                              </p>
                            </div>
                          </details>
                        ))}
                      </div>
                    )}
                  </div>
                )}
              </div>

              {/* 最近入库文档列表 */}
              <div className="rounded-[22px] border border-brand-ink/5 bg-brand-surface p-6 shadow-[0_8px_30px_rgba(0,0,0,0.02)]">
                <div className="mb-4 flex items-center justify-between">
                  <h3 className="text-sm font-bold text-brand-primary">最新入库资料</h3>
                  <button
                    onClick={() => setActiveTab('docs')}
                    className="text-xs text-brand-teal font-semibold hover:underline"
                  >
                    查看全部资料库 →
                  </button>
                </div>

                {docsLoading ? (
                  <p className="py-8 text-center text-xs text-brand-tertiary">加载文档列表中...</p>
                ) : !Array.isArray(docs) || docs.length === 0 ? (
                  <div className="flex flex-col items-center gap-2 py-10 text-center">
                    <AlertCircle size={20} className="text-brand-faint" />
                    <p className="text-xs text-brand-tertiary">
                      {isOnline ? '暂无入库文档，请先在“文件上传”中添加材料' : '知识库服务离线'}
                    </p>
                  </div>
                ) : (
                  <div className="space-y-2">
                    {docs.slice(0, 8).map((doc, idx) => (
                      <div
                        key={idx}
                        className="flex items-center justify-between gap-3 rounded-xl border border-brand-ink/5 bg-brand-canvas/30 p-3 hover:bg-brand-canvas/60"
                      >
                        <div className="flex items-center gap-2.5 min-w-0">
                          <FileText size={15} className="text-brand-teal shrink-0" />
                          <span className="truncate text-xs font-semibold text-brand-primary">
                            {doc.title || doc.path}
                          </span>
                        </div>
                        <span className="text-[11px] text-brand-tertiary font-mono shrink-0">
                      {doc.updated || doc.updated_at || '已入库'}
                        </span>
                      </div>
                    ))}
                  </div>
                )}
              </div>
            </div>
          )}

          {/* 2. 文件上传 Tab */}
          {activeTab === 'upload' && (
            <FileUpload
              onUploadSuccess={() => {
                mutateDash();
                setActiveTab('pipeline');
              }}
            />
          )}

          {/* 3. AI 流水线 Tab */}
          {activeTab === 'pipeline' && (
            <ProcessPipeline onPreviewFile={(fileId) => handleOpenPreview(fileId)} />
          )}

          {/* 4. 资料库 Tab */}
          {activeTab === 'docs' && <DocsLibrary />}

          {/* 5. 模型设置 Tab */}
          {activeTab === 'settings' && <KbSettings />}
        </div>
      </div>

      {/* 文件预览与编辑抽屉 */}
      <FilePreviewDrawer
        fileId={previewFileId}
        open={drawerOpen}
        onOpenChange={setDrawerOpen}
        onFileUpdated={() => {
          mutateDash();
          mutateDocs();
        }}
      />

      {/* 悬浮 RAG 对话问答助手 */}
      <ChatAssistant />
    </div>
  );
}
