import { lazy, Suspense, useState } from 'react';
import { useWorkflow } from '../../api/fetcher';
import { useTheme } from '../../theme';
import { useFocusMode } from '../../utils/focusMode';
import CreateTaskDialog from '../tasks/CreateTaskDialog';
import { IS_COMMUNITY_BUILD } from '../../buildVariant';
import Button from '../ui/Button';
import { Eye, FileSearch, Layers, Menu, Moon, PackageOpen, Plus, Sun } from 'lucide-react';

const LocalImportDialog = IS_COMMUNITY_BUILD
  ? null
  : lazy(() => import('../../CommunityUnavailable'));

export default function Topbar({ onOpenMenu }: { onOpenMenu?: () => void }) {
  const { data: workflow } = useWorkflow();
  const { mode, toggle } = useTheme();
  const { focusMode, setFocusMode } = useFocusMode();
  const [isDialogOpen, setIsDialogOpen] = useState(false);
  const [isImportOpen, setIsImportOpen] = useState(false);

  return (
    <>
      <header className="flex min-h-[60px] flex-none items-center justify-between gap-3 border-b border-brand-line bg-brand-surface px-4 sm:px-6">
        <div className="flex min-w-0 items-center gap-2 sm:gap-3">
          <button
            type="button"
            aria-label="打开导航菜单"
            className="grid h-9 w-9 flex-none cursor-pointer place-items-center rounded-lg text-brand-secondary transition-colors hover:bg-brand-canvas hover:text-brand-primary focus-visible:outline-2 focus-visible:outline-brand-teal lg:hidden"
            onClick={onOpenMenu}
          >
            <Menu size={18} aria-hidden="true" />
          </button>
          <h1 className="truncate text-[14px] font-semibold tracking-tight text-brand-primary">内容生产控制台</h1>
          {focusMode === 'executive' && (
            <span className="hidden xl:inline-flex items-center rounded-md bg-brand-subtle px-2 py-0.5 text-[11px] font-medium text-brand-tertiary">
              极简决策模式（耗时账本已收折）
            </span>
          )}
        </div>

        <div className="flex flex-none items-center gap-2 sm:gap-3">
          {/* 经营决策模式与标准工作流模式切换（与主舞台真实联动并持久化） */}
          <div
            role="group"
            aria-label="控制台视窗密度"
            className="hidden md:flex items-center rounded-lg border border-brand-line bg-brand-subtle p-0.5 text-xs"
          >
            <button
              type="button"
              aria-pressed={focusMode === 'executive'}
              onClick={() => setFocusMode('executive')}
              className={`flex cursor-pointer items-center gap-1.5 rounded-md px-2.5 py-1 font-medium transition-all focus-visible:outline-2 focus-visible:outline-brand-teal ${
                focusMode === 'executive'
                  ? 'bg-brand-surface text-brand-primary shadow-2xs font-semibold'
                  : 'text-brand-secondary hover:text-brand-primary'
              }`}
              title="极简经营视窗：首屏聚焦门禁与成稿决策，收折底层耗时账本"
            >
              <Eye size={12} aria-hidden="true" />
              决策视窗
            </button>
            <button
              type="button"
              aria-pressed={focusMode === 'standard'}
              onClick={() => setFocusMode('standard')}
              className={`flex cursor-pointer items-center gap-1.5 rounded-md px-2.5 py-1 font-medium transition-all focus-visible:outline-2 focus-visible:outline-brand-teal ${
                focusMode === 'standard'
                  ? 'bg-brand-surface text-brand-primary shadow-2xs font-semibold'
                  : 'text-brand-secondary hover:text-brand-primary'
              }`}
              title="全量生产工作流：展开阶段耗时账本与全链路工程细节"
            >
              <Layers size={12} aria-hidden="true" />
              全量流
            </button>
          </div>

          {/* 企业事实溯源核验徽章 */}
          <div className="hidden lg:flex items-center gap-1.5 rounded-full border border-brand-teal/20 bg-brand-tealSubtle px-2.5 py-0.5 text-[11px] font-semibold text-brand-teal">
            <FileSearch size={12} aria-hidden="true" />
            按来源核对事实
          </div>

          {workflow && (
            <span className="tabular-nums hidden items-center gap-2 rounded-full bg-brand-canvas border border-brand-line px-3 py-1 text-[11px] font-medium text-brand-secondary sm:inline-flex">
              <span className="h-1.5 w-1.5 rounded-full bg-brand-tealLight" />
              工作流 {workflow.version}
            </span>
          )}
          <button
            type="button"
            onClick={toggle}
            aria-label={mode === 'dark' ? '切换到浅色模式' : '切换到深色模式'}
            title={mode === 'dark' ? '切换到浅色模式' : '切换到深色模式'}
            className="grid h-8 w-8 flex-none cursor-pointer place-items-center rounded-lg border border-brand-line bg-brand-surface text-brand-secondary transition-all hover:border-brand-teal/40 hover:text-brand-teal focus-visible:outline-2 focus-visible:outline-brand-teal"
          >
            {mode === 'dark' ? <Sun size={15} aria-hidden="true" /> : <Moon size={15} aria-hidden="true" />}
          </button>
          {!IS_COMMUNITY_BUILD && <Button
            size="sm"
            variant="secondary"
            className="px-2.5 sm:px-3"
            onClick={() => setIsImportOpen(true)}
            title="跳过 AI 创作，直接导入本地文案与封面进入 9245 填充、自评与 GEO 追踪"
          >
            <PackageOpen size={14} aria-hidden="true" />
            导入本地成品
          </Button>}
          <Button size="sm" className="px-2.5 sm:px-3" onClick={() => setIsDialogOpen(true)}>
            <Plus size={14} aria-hidden="true" />
            新建任务
          </Button>
        </div>
      </header>

      <CreateTaskDialog isOpen={isDialogOpen} onClose={() => setIsDialogOpen(false)} />
      {!IS_COMMUNITY_BUILD && LocalImportDialog && <Suspense fallback={null}><LocalImportDialog isOpen={isImportOpen} onClose={() => setIsImportOpen(false)} /></Suspense>}
    </>
  );
}
