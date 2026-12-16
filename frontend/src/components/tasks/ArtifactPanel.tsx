import { useEffect, useMemo, useState } from 'react';
import { ChevronRight, Package, BookOpen } from 'lucide-react';
import clsx from 'clsx';
import type { Artifact } from '../../api/types';
import { fetcher } from '../../api/fetcher';
import type { KbRetrieveResult } from '../../api/fetcher';
import ContentDiffPanel from './ContentDiffPanel';

const artifactLabels: Record<string, string> = {
  task_brief: '任务简报',
  topic_brief: '选题简报',
  source_candidates: '网文候选源',
  fact_pack: '事实依据包',
  approved_fact_pack: '事实清单',
  outline: '大纲初稿',
  approved_outline: '确认大纲',
  draft_copy: '内容初稿',
  reviewed_copy: '复核文稿',
  platform_copy: '多平台文案',
  media_package: '封面与媒体',
  fill_verification: '填充后回读',
  publication_receipt: '发布回执',
  reference_document: '参考文档',
  target_platform: '目标平台',
  user_request: '用户需求',
  geo_feedback:'GEO 下一轮建议',
};

export function artifactPreviewText(content: unknown): string {
  if (!content) return '无内容';
  if (typeof content === 'string') return content.trim();

  if (typeof content === 'object') {
    const record = content as Record<string, unknown>;
    if (typeof record.summary === 'string') return record.summary;
    if (record.platform_copy) return '包含各平台独立改写文案';
    if (record.sections) {
      return Array.isArray(record.sections) ? `包含 ${record.sections.length} 个段落` : '包含正文结构';
    }
    if (record.record_count !== undefined) return `已检索 ${String(record.record_count)} 条查重记录`;
    if(record.source_type==='industry_baseline')return `行业基线建议：画像 ${String(record.profile_id || '-')} · 项目 #${String(record.project_id || '-')} · 观测 ${String(record.window_id || record.run_id || '-')}`;
    if (record.diagnostic_record_id != null && record.attribution_record_id != null) return `GEO 项目 #${String(record.project_id ?? '-')} · 诊断 #${String(record.diagnostic_record_id)} · 归因 #${String(record.attribution_record_id)} · 待补证据 ${Array.isArray(record.content_gaps) ? record.content_gaps.length : 0} 项`;
    if (record.provided === false) return '未提供';

    let bestString = '';
    for (const val of Object.values(record)) {
      if (typeof val === 'string' && val.length > bestString.length) bestString = val;
    }
    return bestString || '复杂结构数据';
  }
  return String(content);
}

function asRecord(value: unknown): Record<string, unknown> | null {
  return value && typeof value === 'object' && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

function asText(value: unknown): string | null {
  return typeof value === 'string' && value.trim() ? value.trim() : null;
}

function stringList(value: unknown): string[] {
  return Array.isArray(value)
    ? value.filter((item): item is string => typeof item === 'string' && item.trim().length > 0)
    : [];
}

function ArtifactContentPreview({ artifact }: { artifact: Artifact }) {
  const content = asRecord(artifact.content);
  if (!content) {
    return <p className="px-5 py-4 text-[13px] leading-relaxed text-brand-secondary">{artifactPreviewText(artifact.content)}</p>;
  }

  const workingTitle = asText(content.working_title);
  const summary = asText(content.summary) || asText(content.message);
  const titleOptions = Array.isArray(content.title_options)
    ? content.title_options.map(asRecord).filter((item): item is Record<string, unknown> => item !== null)
    : [];
  const sections = Array.isArray(content.structure)
    ? content.structure.map(asRecord).filter((item): item is Record<string, unknown> => item !== null)
    : [];
  const missingInformation = stringList(content.missing_information);
  const simpleEntries = Object.entries(content)
    .filter(([key, value]) => !['working_title', 'summary', 'message', 'title_options', 'structure', 'missing_information'].includes(key) && typeof value === 'string')
    .slice(0, 4);

  return (
    <div className="border-t border-brand-ink/6 bg-brand-canvas px-5 py-4 text-[12px] leading-relaxed text-brand-secondary">
      {workingTitle && (
        <div className="mb-3 rounded-xl bg-brand-surface px-3 py-2.5">
          <p className="text-[10px] font-semibold text-brand-tertiary">工作标题</p>
          <p className="mt-1 text-[13px] font-semibold text-brand-primary">{workingTitle}</p>
        </div>
      )}
      {summary && <p className="mb-3">{summary}</p>}
      {titleOptions.length > 0 && (
        <div className="mb-3">
          <p className="mb-1.5 text-[10px] font-semibold text-brand-tertiary">标题备选</p>
          <ul className="grid gap-1.5">
            {titleOptions.map((option, index) => (
              <li key={index} className="rounded-lg bg-brand-surface px-3 py-2">
                <strong className="text-brand-primary">{asText(option.title) || `标题方案 ${index + 1}`}</strong>
                {asText(option.risk_note) && <span className="mt-0.5 block text-[11px] text-brand-amber">边界：{asText(option.risk_note)}</span>}
              </li>
            ))}
          </ul>
        </div>
      )}
      {sections.length > 0 && (
        <div className="mb-3">
          <p className="mb-1.5 text-[10px] font-semibold text-brand-tertiary">结构摘要</p>
          <ul className="grid gap-1.5">
            {sections.map((section, index) => (
              <li key={index} className="rounded-lg bg-brand-surface px-3 py-2">
                <strong className="text-brand-primary">{asText(section.section) || `第 ${index + 1} 节`}</strong>
                {asText(section.purpose) && <span className="mt-0.5 block">{asText(section.purpose)}</span>}
              </li>
            ))}
          </ul>
        </div>
      )}
      {missingInformation.length > 0 && (
        <div className="mb-3 rounded-xl border border-brand-amber/20 bg-brand-amberSubtle px-3 py-2.5">
          <p className="text-[10px] font-semibold text-brand-amber">待补充信息</p>
          <ul className="mt-1 grid gap-1 text-[11px]">{missingInformation.map((item, index) => <li key={index}>• {item}</li>)}</ul>
        </div>
      )}
      {simpleEntries.map(([key, value]) => (
        <div key={key} className="mb-2 rounded-lg bg-brand-surface px-3 py-2">
          <p className="text-[10px] font-semibold text-brand-tertiary">{key.replace(/_/g, ' ')}</p>
          <p className="mt-0.5">{String(value)}</p>
        </div>
      ))}
      {!workingTitle && !summary && !titleOptions.length && !sections.length && !missingInformation.length && !simpleEntries.length && (
        <p>{artifactPreviewText(artifact.content)}</p>
      )}
      <details className="mt-3">
        <summary className="cursor-pointer text-[11px] text-brand-tertiary hover:text-brand-primary">查看原始数据</summary>
        <pre className="custom-scrollbar mt-2 max-h-[260px] overflow-auto whitespace-pre-wrap break-words rounded-lg bg-brand-surface p-3 font-mono text-[10px] leading-relaxed text-brand-secondary">{JSON.stringify(artifact.content, null, 2)}</pre>
      </details>
    </div>
  );
}

export default function ArtifactPanel({
  artifacts,
  taskId,
  targetPlatforms,
}: {
  artifacts: Artifact[];
  taskId: string;
  targetPlatforms: string[];
}) {
  // 知识库参考资料：根据 artifact 中的 working_title 自动检索
  const [kbResults, setKbResults] = useState<KbRetrieveResult | null>(null);
  const [kbLoading, setKbLoading] = useState(false);

  // 从 hero artifact 提取稳定的检索 query，避免 useEffect 因 artifacts 引用变化反复触发
  const kbQuery = useMemo(() => {
    if (!artifacts || artifacts.length === 0) return '';
    const contentArtifact = artifacts.find((a) =>
      ['draft_copy', 'outline', 'approved_outline', 'topic_brief'].includes(a.artifact_type),
    );
    if (!contentArtifact) return '';
    const content = contentArtifact.content as Record<string, unknown> | null;
    const q =
      (typeof content?.working_title === 'string' && content.working_title.trim()) ||
      (typeof content?.summary === 'string' && content.summary.trim().slice(0, 60)) ||
      '';
    return q && q.length >= 2 ? q : '';
  }, [artifacts]);

  useEffect(() => {
    if (!kbQuery) return;

    let cancelled = false;
    setKbLoading(true);
    fetcher(`/api/kb/retrieve?query=${encodeURIComponent(kbQuery)}&limit=3`)
      .then((data) => {
        if (!cancelled) setKbResults(data as KbRetrieveResult);
      })
      .catch(() => {
        /* 知识库离线时静默忽略 */
      })
      .finally(() => {
        if (!cancelled) setKbLoading(false);
      });
    return () => { cancelled = true; };
  }, [kbQuery]);

  if (!artifacts || artifacts.length === 0) {
    return (
      <div className="p-10 text-center text-brand-tertiary">
        <div className="mx-auto mb-3 grid h-11 w-11 place-items-center rounded-xl bg-brand-canvas text-brand-faint">
          <Package size={20} />
        </div>
        <strong className="mb-1 block text-[13px] font-medium text-brand-secondary">暂无产出</strong>
        <span className="text-[12px]">智能体执行后，产物会出现在这里</span>
      </div>
    );
  }

  const heroPriority = ['draft_copy', 'platform_copy', 'outline', 'approved_outline', 'approved_fact_pack'];
  const sorted = [...artifacts].sort((a, b) => {
    let ai = heroPriority.indexOf(a.artifact_type);
    let bi = heroPriority.indexOf(b.artifact_type);
    if (ai === -1) ai = 999;
    if (bi === -1) bi = 999;
    return ai - bi;
  });

  let heroArtifact: Artifact | null = null;
  let subArtifacts: Artifact[] = [];

  if (heroPriority.includes(sorted[0]?.artifact_type)) {
    heroArtifact = sorted[0];
    subArtifacts = sorted.slice(1);
  } else {
    subArtifacts = sorted;
  }

  const renderArtifactDetail = (artifact: Artifact) => (
    <>
      <ArtifactContentPreview artifact={artifact} />
      {artifact.artifact_type === 'platform_copy' && (
        <ContentDiffPanel
          key={`${taskId}:${artifact.artifact_id}`}
          taskId={taskId}
          artifactType={artifact.artifact_type}
          platforms={targetPlatforms}
        />
      )}
    </>
  );

  return (
    <div className="flex flex-col gap-4">
      {heroArtifact && (
        <details className="group overflow-hidden rounded-xl border border-brand-ink/6 bg-brand-surface" open>
          <summary className="cursor-pointer select-none p-4 transition-colors hover:bg-brand-ink/[0.02]">
            <div className="flex w-full items-center justify-between">
              <div className="grid gap-1">
                <strong className="text-[13px] font-semibold tracking-tight text-brand-primary">
                  {artifactLabels[heroArtifact.artifact_type] || heroArtifact.artifact_type}
                </strong>
                <small className="text-[10px] font-medium uppercase tracking-wide text-brand-teal">
                  {heroArtifact.producer_agent}
                </small>
              </div>
              <ChevronRight size={16} className="text-brand-tertiary transition-transform group-open:rotate-90" />
            </div>
            <div className="mt-3 line-clamp-3 border-l-2 border-brand-teal/25 pl-3 text-[12px] leading-relaxed text-brand-secondary">
              {artifactPreviewText(heroArtifact.content)}
            </div>
          </summary>
          {renderArtifactDetail(heroArtifact)}
        </details>
      )}

      {subArtifacts.length > 0 && (
        <div>
          <div className="mb-3 flex items-center gap-2 pl-1">
            <h3 className="text-[12px] font-semibold text-brand-secondary">其他产物</h3>
            <span className="text-[11px] text-brand-tertiary">{subArtifacts.length} 项</span>
          </div>
          <div className="flex flex-col gap-2">
            {subArtifacts.map((artifact) => (
              <details
                key={artifact.artifact_id}
                className="group overflow-hidden rounded-xl border border-brand-ink/6 bg-brand-surface"
              >
                <summary className="flex cursor-pointer select-none flex-col gap-1.5 px-3.5 py-3 transition-colors hover:bg-brand-ink/[0.02]">
                  <div className="flex w-full items-center justify-between">
                    <strong className="text-[12px] font-semibold text-brand-primary">
                      {artifactLabels[artifact.artifact_type] || artifact.artifact_type}
                    </strong>
                    <ChevronRight size={14} className="text-brand-tertiary transition-transform group-open:rotate-90" />
                  </div>
                  <span className="truncate text-[11px] text-brand-tertiary">
                    {artifactPreviewText(artifact.content)}
                  </span>
                </summary>
                {renderArtifactDetail(artifact)}
              </details>
            ))}
          </div>
        </div>
      )}

      {/* 知识库参考资料 */}
      {kbLoading && (
        <div className="flex items-center gap-2 rounded-xl border border-brand-teal/15 bg-brand-tealSubtle/20 px-4 py-3">
          <BookOpen size={14} className="flex-none animate-pulse text-brand-teal" />
          <span className="text-[12px] font-semibold text-brand-teal">检索知识库中...</span>
        </div>
      )}
      {!kbLoading && kbResults && kbResults.count > 0 && (
        <details className="group overflow-hidden rounded-xl border border-brand-teal/15 bg-brand-tealSubtle/20">
          <summary className="flex cursor-pointer select-none items-center gap-2.5 px-4 py-3 transition-colors hover:bg-brand-teal/[0.04]">
            <BookOpen size={14} className="flex-none text-brand-teal" />
            <strong className="text-[12px] font-semibold text-brand-teal">
              知识库参考
            </strong>
            <span className="text-[11px] text-brand-tertiary">
              {kbResults.count} 条相关条文
            </span>
            <ChevronRight size={14} className="ml-auto text-brand-tertiary transition-transform group-open:rotate-90" />
          </summary>
          <div className="border-t border-brand-teal/10 px-4 py-3">
            <div className="flex flex-col gap-2">
              {kbResults.results.map((item, idx) => (
                <div key={idx} className="rounded-lg bg-brand-surface px-3 py-2.5">
                  <div className="flex items-center justify-between">
                    <strong className="text-[12px] font-semibold text-brand-primary">{item.title}</strong>
                    <span className={clsx(
                      'rounded-full px-1.5 py-0.5 text-[9px] font-semibold',
                      item.method === 'vector'
                        ? 'bg-brand-tealSubtle text-brand-teal'
                        : 'bg-brand-ink/5 text-brand-secondary',
                    )}>
                      {item.method === 'vector' ? '向量' : '关键词'}
                    </span>
                  </div>
                  <p className="mt-1.5 line-clamp-3 text-[11px] leading-relaxed text-brand-secondary">
                    {item.content_snippet}
                  </p>
                  <span className="mt-1 block text-[10px] text-brand-tertiary">{item.source_path}</span>
                </div>
              ))}
            </div>
          </div>
        </details>
      )}
    </div>
  );
}
