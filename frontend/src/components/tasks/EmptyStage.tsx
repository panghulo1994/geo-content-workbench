import React from 'react';
import {
  Sparkles,
  ArrowRight,
  ShieldAlert,
  Landmark,
  Target,
  ShieldCheck,
  Bot,
  Globe,
  Activity,
  BarChart3,
  Database,
  Lightbulb,
  PackageOpen,
} from 'lucide-react';
import CreateTaskDialog from './CreateTaskDialog';
import { IS_COMMUNITY_BUILD } from '../../buildVariant';
import { useSystemMetrics } from '../../api/fetcher';

const LocalImportDialog = IS_COMMUNITY_BUILD
  ? null
  : React.lazy(() => import('../../CommunityUnavailable'));

const templates = [
  {
    id: 'customer_questions',
    icon: ShieldAlert,
    title: '客户问题与企业价值',
    tag: '企业品牌 · 产品 · 服务',
    desc: '围绕客户的实际问题，说明产品服务的价值、适用场景与选择依据',
    focus: '围绕目标客户的需求与使用场景，依据本企业提供的产品服务资料、可核验案例与交付能力，生成实用答疑与选型清单。明确哪些问题能解决、适合哪些客户、还需要补充哪些证据；不编造效果或案例。',
  },
  {
    id: 'service_solution',
    icon: Landmark,
    title: '方案比较与案例说明',
    tag: '服务交付 · 选型 · 客户案例',
    desc: '把产品资料、服务流程与案例证据整理成客户看得懂的方案说明',
    focus: '针对客户选择产品或服务时的关键问题，依据已提供的企业资料说明比较维度、交付步骤、成本边界与案例证据。区分已验证事实和待核实信息，不虚构客户评价、收益或竞争优势。',
  },
  {
    id: 'geo_defense',
    icon: Target,
    title: 'AI 搜索问题与内容补充',
    tag: '知识自媒体 · 垂直品牌',
    desc: '依据实际搜索观测发现内容缺口，为客户问题补充可核验的解答',
    focus: '基于已有 AI 搜索观测和目标客户的真实问题，识别本企业产品服务信息的内容缺口，撰写有证据支撑的解答。明确观测时间、问题与来源，不把品牌提及当成推荐，不承诺搜索排名或收录效果。',
  },
];

/**
 * 空态引导：没有任务时的第一屏。
 */
export default function EmptyStage() {
  const [dialogOpen, setDialogOpen] = React.useState(false);
  const [presetFocus, setPresetFocus] = React.useState('');
  const [importOpen, setImportOpen] = React.useState(false);
  const { data: metrics } = useSystemMetrics();

  const openWith = (focus: string) => {
    setPresetFocus(focus);
    setDialogOpen(true);
  };

  // 动态数据提取
  const dataReads = metrics?.data_system?.total_reads ?? 0;
  const dataContent = metrics?.data_system?.total_content ?? 0;
  const dataTasks = metrics?.data_system?.total_tasks ?? 0;
  const dataPlatforms = metrics?.data_system?.active_platforms ?? 0;

  const geoProjects = metrics?.geo_system?.projects_count ?? 0;
  const geoBaselines = metrics?.geo_system?.baselines_count ?? 0;
  const geoModels = metrics?.geo_system?.ai_models_monitored ?? 0;
  void dataReads;
  void dataPlatforms;
  void geoProjects;

  return (
    <div className="relative flex min-h-[calc(100vh-140px)] w-full flex-col items-center justify-center px-4 py-8">
      <div className="pointer-events-none absolute inset-0 flex items-center justify-center overflow-hidden">
        <div className="h-[420px] w-[580px] rounded-full bg-gradient-to-tr from-brand-teal/10 via-brand-tealLight/6 to-brand-teal/4 blur-3xl" />
      </div>

      <div className="relative z-10 w-full max-w-3xl text-center">
        {/* 顶部质感徽标 */}
        <div className="mx-auto mb-5 flex h-13 w-13 items-center justify-center rounded-2xl border border-brand-line bg-brand-surface p-2.5 shadow-sm ring-4 ring-brand-subtle transition-transform duration-300 hover:scale-105">
          <div className="flex h-full w-full items-center justify-center rounded-xl bg-brand-teal text-white">
            <Sparkles size={20} aria-hidden="true" />
          </div>
        </div>

        {/* 顶端胶囊标签 */}
        <div className="inline-flex items-center gap-1.5 rounded-full border border-brand-line bg-brand-surface px-3 py-1 text-[11px] font-semibold text-brand-secondary shadow-2xs mb-3">
          <span className="h-1.5 w-1.5 rounded-full bg-brand-teal animate-pulse" />
          垂直专业赛道 · 企业级 GEO 增长工作台
        </div>

        {/* 方案主标题 */}
        <h1 className="text-2xl font-extrabold tracking-tight text-brand-primary sm:text-3xl lg:text-4xl">
          从企业知识出发，回答客户真正关心的问题
        </h1>

        {/* 方案副标题 */}
        <p className="mx-auto mt-3 max-w-2xl text-xs sm:text-sm leading-relaxed text-brand-secondary">
          面向<span className="font-semibold text-brand-primary">企业品牌、产品服务与专业内容团队</span>，围绕客户需求和企业事实完成选题、创作、质检与平台适配。发布由你手动完成，GEO 效果依据真实观测评估。
        </p>

        {/* 核心主动作 */}
        <div className="mt-7 flex flex-wrap items-center justify-center gap-3">
          <button
            type="button"
            onClick={() => openWith('')}
            className="group inline-flex h-11 items-center gap-2 rounded-xl bg-brand-teal px-6 text-xs font-semibold text-white shadow-md transition-all duration-200 hover:bg-brand-tealHover focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-brand-teal cursor-pointer"
          >
            <Sparkles size={14} aria-hidden="true" className="transition-transform group-hover:rotate-12" />
            <span>新建创作任务</span>
            <ArrowRight size={14} aria-hidden="true" className="opacity-80 transition-transform group-hover:translate-x-0.5" />
          </button>
          {!IS_COMMUNITY_BUILD && <button
            type="button"
            onClick={() => setImportOpen(true)}
            className="inline-flex h-11 items-center gap-2 rounded-xl border border-brand-teal/35 bg-brand-surface px-5 text-xs font-semibold text-brand-teal shadow-xs transition-all duration-200 hover:border-brand-teal hover:bg-brand-tealSubtle focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-brand-teal cursor-pointer"
          >
            <PackageOpen size={14} aria-hidden="true" />
            <span>导入本地成品直通车</span>
          </button>}
        </div>

        {/* Dynamic content and GEO workflow entry points. */}
        <div className="mt-10 grid grid-cols-1 gap-3.5 sm:grid-cols-3">
          {/* 卡片 1: 客户需求与企业知识 + 数据系统真实统计 */}
          <button
            type="button"
            onClick={() => openWith(templates[0].focus)}
            className="group relative flex cursor-pointer flex-col justify-between rounded-2xl border border-brand-line bg-brand-surface p-4.5 text-left shadow-2xs transition-all duration-200 hover:-translate-y-0.5 hover:border-brand-teal/40 hover:shadow-md focus-visible:outline-2 focus-visible:outline-brand-teal"
          >
            <div>
              <div className="flex items-center justify-between gap-2">
                <div className="flex h-9 w-9 items-center justify-center rounded-xl bg-brand-tealSubtle text-brand-teal transition-colors group-hover:bg-brand-teal group-hover:text-white">
                  <ShieldAlert size={18} aria-hidden="true" />
                </div>
                <span className="inline-flex items-center gap-1 rounded-full bg-brand-tealSubtle px-2 py-0.5 text-[10px] font-semibold text-brand-teal">
                  <Activity size={10} aria-hidden="true" className="animate-pulse" />
                  数据系统联动
                </span>
              </div>
              <div className="mt-3">
                <span className="rounded-md bg-brand-subtle px-1.5 py-0.5 text-[10px] font-medium text-brand-secondary">
                  {templates[0].tag}
                </span>
              </div>
              <div className="mt-1 flex items-center justify-between gap-1">
                <strong className="text-xs font-bold text-brand-primary transition-colors group-hover:text-brand-teal">
                  {templates[0].title}
                </strong>
                <ArrowRight size={12} aria-hidden="true" className="opacity-0 transition-all -translate-x-1 group-hover:opacity-100 group-hover:translate-x-0 text-brand-tertiary" />
              </div>
              <p className="mt-1 text-[11px] leading-relaxed text-brand-secondary">
                {templates[0].desc}
              </p>
            </div>

            {/* 底部实时数据指标徽章 */}
            <div className="tabular-nums mt-4 pt-3 border-t border-brand-line flex items-center justify-between text-[10px] text-brand-secondary">
              <span className="flex items-center gap-1">
                <Database size={11} aria-hidden="true" className="text-brand-tertiary" />
                已纳管任务 <strong className="font-semibold text-brand-primary">{dataTasks}</strong>
              </span>
              <span>
                全网底稿 <strong className="font-semibold text-brand-teal">{dataContent}</strong> 件
              </span>
            </div>
          </button>

          {/* 卡片 2: 方案比较与案例说明 + GEO 诊断系统战报 */}
          <button
            type="button"
            onClick={() => openWith(templates[1].focus)}
            className="group relative flex cursor-pointer flex-col justify-between rounded-2xl border border-brand-line bg-brand-surface p-4.5 text-left shadow-2xs transition-all duration-200 hover:-translate-y-0.5 hover:border-brand-teal/40 hover:shadow-md focus-visible:outline-2 focus-visible:outline-brand-teal"
          >
            <div>
              <div className="flex items-center justify-between gap-2">
                <div className="flex h-9 w-9 items-center justify-center rounded-xl bg-brand-heldSubtle text-brand-held transition-colors group-hover:bg-brand-teal group-hover:text-white">
                  <Landmark size={18} aria-hidden="true" />
                </div>
                <span className="inline-flex items-center gap-1 rounded-full bg-brand-heldSubtle px-2 py-0.5 text-[10px] font-semibold text-brand-held">
                  <BarChart3 size={10} aria-hidden="true" />
                  GEO 系统联动
                </span>
              </div>
              <div className="mt-3">
                <span className="rounded-md bg-brand-subtle px-1.5 py-0.5 text-[10px] font-medium text-brand-secondary">
                  {templates[1].tag}
                </span>
              </div>
              <div className="mt-1 flex items-center justify-between gap-1">
                <strong className="text-xs font-bold text-brand-primary transition-colors group-hover:text-brand-teal">
                  {templates[1].title}
                </strong>
                <ArrowRight size={12} aria-hidden="true" className="opacity-0 transition-all -translate-x-1 group-hover:opacity-100 group-hover:translate-x-0 text-brand-tertiary" />
              </div>
              <p className="mt-1 text-[11px] leading-relaxed text-brand-secondary">
                {templates[1].desc}
              </p>
            </div>

            {/* 底部实时数据指标徽章 */}
            <div className="tabular-nums mt-4 pt-3 border-t border-brand-line flex items-center justify-between text-[10px] text-brand-secondary">
              <span className="flex items-center gap-1">
                <Target size={11} aria-hidden="true" className="text-brand-teal" />
                {geoModels} 大模型打靶
              </span>
              <span>
                基线样本 <strong className="font-semibold text-brand-primary">{geoBaselines}</strong> 条
              </span>
            </div>
          </button>

          {/* Card 3: topic research, content improvement, and GEO evidence. */}
          <button
            type="button"
            onClick={() => openWith(templates[2].focus)}
            className="group relative flex cursor-pointer flex-col justify-between rounded-2xl border border-brand-line bg-brand-surface p-4.5 text-left shadow-2xs transition-all duration-200 hover:-translate-y-0.5 hover:border-brand-teal/40 hover:shadow-md focus-visible:outline-2 focus-visible:outline-brand-teal"
          >
            <div>
              <div className="flex items-center justify-between gap-2">
                <div className="flex h-9 w-9 items-center justify-center rounded-xl bg-brand-amberSubtle text-brand-amber transition-colors group-hover:bg-brand-teal group-hover:text-white">
                  <Target size={18} aria-hidden="true" />
                </div>
                <span className="inline-flex items-center gap-1 rounded-full bg-brand-amberSubtle px-2 py-0.5 text-[10px] font-semibold text-brand-amber">
                  <ShieldCheck size={10} aria-hidden="true" />
                  内容与 GEO
                </span>
              </div>
              <div className="mt-3">
                <span className="rounded-md bg-brand-subtle px-1.5 py-0.5 text-[10px] font-medium text-brand-secondary">
                  {templates[2].tag}
                </span>
              </div>
              <div className="mt-1 flex items-center justify-between gap-1">
                <strong className="text-xs font-bold text-brand-primary transition-colors group-hover:text-brand-teal">
                  {templates[2].title}
                </strong>
                <ArrowRight size={12} aria-hidden="true" className="opacity-0 transition-all -translate-x-1 group-hover:opacity-100 group-hover:translate-x-0 text-brand-tertiary" />
              </div>
              <p className="mt-1 text-[11px] leading-relaxed text-brand-secondary">
                {templates[2].desc}
              </p>
            </div>

            {/* 底部实时数据指标徽章 */}
            <div className="tabular-nums mt-4 pt-3 border-t border-brand-line flex items-center justify-between text-[10px] text-brand-secondary">
              <span className="flex items-center gap-1">
                <Globe size={11} aria-hidden="true" className="text-brand-amber" />
                GEO 项目 <strong className="font-semibold text-brand-primary">{geoProjects}</strong>
              </span>
            </div>
          </button>
        </div>

        {/* 商业信任背书标签带 (Trust Bar) */}
        <div className="mt-7 flex flex-wrap items-center justify-center gap-2 sm:gap-4 text-[11px] font-medium text-brand-secondary">
          <span className="inline-flex items-center gap-1 rounded-lg border border-brand-teal/25 bg-brand-tealSubtle px-2.5 py-1 text-brand-teal shadow-2xs">
            <ShieldCheck size={13} aria-hidden="true" className="text-brand-teal" />
            企业事实与知识库溯源
          </span>
          <span className="inline-flex items-center gap-1 rounded-lg border border-brand-line bg-brand-surface px-2.5 py-1 shadow-2xs">
            <Bot size={13} aria-hidden="true" className="text-brand-primary" />
            6 大专家智能体协同核验
          </span>
          <span className="inline-flex items-center gap-1 rounded-lg border border-brand-line bg-brand-surface px-2.5 py-1 shadow-2xs">
            <Globe size={13} aria-hidden="true" className="text-brand-teal" />
            草稿填充需配置本地浏览器连接器
          </span>
          <span className="inline-flex items-center gap-1 rounded-lg border border-brand-line bg-brand-surface px-2.5 py-1 shadow-2xs">
            <Target size={13} aria-hidden="true" className="text-brand-amber" />
            AI 搜索观测与证据复核
          </span>
        </div>

        <div className="mt-5 flex items-center justify-center gap-1.5 text-[11px] text-brand-tertiary">
          <Lightbulb size={13} aria-hidden="true" className="text-brand-amber" />
          <span>可输入客户问题，上传企业介绍、产品说明或案例素材（.md），也可点击上方模板启动</span>
        </div>
      </div>

      <CreateTaskDialog
        isOpen={dialogOpen}
        onClose={() => setDialogOpen(false)}
        initialFocus={presetFocus}
      />
      {!IS_COMMUNITY_BUILD && LocalImportDialog && <React.Suspense fallback={null}><LocalImportDialog
        isOpen={importOpen}
        onClose={() => setImportOpen(false)}
      /></React.Suspense>}
    </div>
  );
}
