import { useEffect, useMemo, useState } from 'react';
import { AlertTriangle, ChevronRight, FileDiff, Loader2 } from 'lucide-react';
import { fetcher } from '../../api/fetcher';
import {
  buildArtifactHistoryPath,
  normalizeContentDiffRows,
  type ArtifactDiffValue,
  type ArtifactHistoryResponse,
} from '../../api/contentDiff';
import { platformLabels } from '../../utils/formatters';

const changeLabels: Record<string, string> = {
  added: '新增',
  removed: '删除',
  modified: '修改',
  unchanged: '未变化',
};

function displayValue(value: ArtifactDiffValue): string {
  if (Array.isArray(value)) return value.join('、') || '空';
  return value || '空';
}

export default function ContentDiffPanel({
  taskId,
  artifactType,
  platforms,
}: {
  taskId: string;
  artifactType: string;
  platforms: string[];
}) {
  const availablePlatforms = useMemo(
    () => [...new Set(platforms.filter((platform) => typeof platform === 'string' && platform.trim()))],
    [platforms],
  );
  const [opened, setOpened] = useState(false);
  const [platform, setPlatform] = useState(availablePlatforms[0] || '');
  const [baseVersion, setBaseVersion] = useState<number | undefined>();
  const [targetVersion, setTargetVersion] = useState<number | undefined>();
  const [data, setData] = useState<ArtifactHistoryResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');

  useEffect(() => {
    if (!availablePlatforms.includes(platform)) {
      setPlatform(availablePlatforms[0] || '');
      setBaseVersion(undefined);
      setTargetVersion(undefined);
    }
  }, [availablePlatforms, platform]);

  useEffect(() => {
    if (!opened || !taskId || artifactType !== 'platform_copy' || !platform) return;

    let cancelled = false;
    setLoading(true);
    setError('');
    const path = buildArtifactHistoryPath({
      taskId,
      artifactType,
      platform,
      baseVersion,
      targetVersion,
    });
    fetcher(path)
      .then((response) => {
        if (!cancelled) setData(response as ArtifactHistoryResponse);
      })
      .catch((reason: unknown) => {
        if (!cancelled) {
          setData(null);
          setError(reason instanceof Error ? reason.message : '版本历史读取失败');
        }
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });

    return () => { cancelled = true; };
  }, [artifactType, baseVersion, opened, platform, targetVersion, taskId]);

  const rows = normalizeContentDiffRows(data?.comparison?.rows || []);
  const selectedBase = baseVersion ?? data?.selection?.base_version ?? '';
  const selectedTarget = targetVersion ?? data?.selection?.target_version ?? '';
  const versions = data?.versions || [];

  if (availablePlatforms.length === 0) return null;

  return (
    <details
      className="group border-t border-brand-ink/6 bg-brand-surface"
      onToggle={(event) => setOpened(event.currentTarget.open)}
    >
      <summary className="flex cursor-pointer select-none items-center gap-2 px-5 py-3 text-[12px] font-semibold text-brand-primary hover:bg-brand-ink/[0.02]">
        <FileDiff size={14} className="text-brand-teal" aria-hidden="true" />
        内容修订对比
        <span className="ml-1 text-[10px] font-normal text-brand-tertiary">只读版本历史</span>
        <ChevronRight size={14} className="ml-auto text-brand-tertiary transition-transform group-open:rotate-90" aria-hidden="true" />
      </summary>

      <div className="border-t border-brand-ink/6">
        <div className="flex flex-wrap items-end gap-3 bg-brand-elevated/40 px-5 py-3">
          <label className="grid gap-1 text-[10px] font-semibold text-brand-tertiary">
            平台
            <select
              aria-label="对比平台"
              className="rounded-lg border border-brand-ink/10 bg-brand-surface px-2.5 py-1.5 text-[11px] text-brand-primary outline-none focus:border-brand-teal/40"
              value={platform}
              onChange={(event) => {
                setPlatform(event.target.value);
                setBaseVersion(undefined);
                setTargetVersion(undefined);
              }}
            >
              {availablePlatforms.map((item) => (
                <option key={item} value={item}>{platformLabels[item] || item}</option>
              ))}
            </select>
          </label>

          {versions.length > 1 && (
            <>
              <label className="grid gap-1 text-[10px] font-semibold text-brand-tertiary">
                基准版本
                <select
                  aria-label="基准版本"
                  className="rounded-lg border border-brand-ink/10 bg-brand-surface px-2.5 py-1.5 text-[11px] text-brand-primary outline-none focus:border-brand-teal/40"
                  value={selectedBase}
                  onChange={(event) => setBaseVersion(Number(event.target.value))}
                >
                  {versions
                    .filter((version) => selectedTarget === '' || version.version < Number(selectedTarget))
                    .map((version) => <option key={version.artifact_id} value={version.version}>v{version.version}</option>)}
                </select>
              </label>
              <label className="grid gap-1 text-[10px] font-semibold text-brand-tertiary">
                目标版本
                <select
                  aria-label="目标版本"
                  className="rounded-lg border border-brand-ink/10 bg-brand-surface px-2.5 py-1.5 text-[11px] text-brand-primary outline-none focus:border-brand-teal/40"
                  value={selectedTarget}
                  onChange={(event) => setTargetVersion(Number(event.target.value))}
                >
                  {versions
                    .filter((version) => selectedBase === '' || version.version > Number(selectedBase))
                    .map((version) => <option key={version.artifact_id} value={version.version}>v{version.version}</option>)}
                </select>
              </label>
            </>
          )}

          {data?.selection?.relation && (
            <span className="pb-1 text-[10px] text-brand-tertiary">
              {data.selection.lineage_confirmed ? '已确认同源版本' : '按已存版本顺序比较'}
            </span>
          )}
        </div>

        {!loading && !error && data?.history_truncated && (
          <p className="border-t border-brand-amber/15 bg-brand-amberSubtle/60 px-5 py-2.5 text-[10px] text-brand-amber" role="status">
            版本选项采用受限窗口，仍有其他版本未列出。
          </p>
        )}

        {loading && (
          <p className="flex items-center gap-2 px-5 py-5 text-[11px] text-brand-tertiary" role="status">
            <Loader2 size={14} className="animate-spin motion-reduce:animate-none" aria-hidden="true" />
            正在读取只读版本历史…
          </p>
        )}

        {!loading && error && (
          <p className="flex items-start gap-2 bg-brand-redSubtle/60 px-5 py-4 text-[11px] leading-relaxed text-brand-red" role="alert">
            <AlertTriangle size={14} className="mt-0.5 flex-none" aria-hidden="true" />
            {error}
          </p>
        )}

        {!loading && !error && data?.code === 'NO_CURRENT_VERSION' && (
          <p className="px-5 py-5 text-[11px] text-brand-tertiary">没有可比较的当前版本；历史稿不会被自动当作当前稿。</p>
        )}
        {!loading && !error && data?.code === 'ONLY_ONE_VERSION' && (
          <p className="px-5 py-5 text-[11px] text-brand-tertiary">仅有一个版本，暂时没有修订差异。</p>
        )}
        {!loading && !error && data?.code === 'NO_BASE_VERSION' && (
          <p className="px-5 py-5 text-[11px] text-brand-tertiary">目标版本之前没有可用的基准版本。</p>
        )}
        {!loading && !error && data && !['NO_CURRENT_VERSION', 'ONLY_ONE_VERSION', 'NO_BASE_VERSION'].includes(data.code) && rows.length === 0 && (
          <p className="px-5 py-5 text-[11px] text-brand-tertiary">所选版本没有可展示的字段变化。</p>
        )}

        {!loading && !error && rows.length > 0 && (
          <>
            {(data?.comparison?.truncated || rows.some((row) => row.beforeTruncated || row.afterTruncated)) && (
              <p className="border-b border-brand-amber/15 bg-brand-amberSubtle/60 px-5 py-2.5 text-[10px] text-brand-amber">
                内容已截断，仅展示接口允许的安全片段。
              </p>
            )}
            <div className="hidden overflow-x-auto sm:block">
              <table className="w-full min-w-[660px] table-fixed border-collapse text-left">
                <caption className="sr-only">平台文案只读版本修订对比</caption>
                <thead className="bg-brand-elevated/50 text-[10px] font-bold text-brand-tertiary">
                  <tr>
                    <th className="w-[14%] px-5 py-3">变化位置</th>
                    <th className="w-[35%] px-5 py-3">基准版本</th>
                    <th className="w-[35%] px-5 py-3">目标版本</th>
                    <th className="w-[16%] px-5 py-3">变化类型</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-brand-ink/6">
                  {rows.map((row) => (
                    <tr key={row.field} className="align-top">
                      <th scope="row" className="px-5 py-4 text-[11px] font-bold text-brand-primary">{row.label}</th>
                      <td className="whitespace-pre-wrap break-words px-5 py-4 text-[11px] leading-relaxed text-brand-secondary">{displayValue(row.before)}</td>
                      <td className="whitespace-pre-wrap break-words px-5 py-4 text-[11px] leading-relaxed text-brand-primary">{displayValue(row.after)}</td>
                      <td className="px-5 py-4 text-[10px] font-semibold text-brand-teal">{changeLabels[row.changeType] || '未知'}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            <div className="divide-y divide-brand-ink/6 sm:hidden">
              {rows.map((row) => (
                <article key={row.field} className="px-5 py-4">
                  <div className="flex items-center justify-between gap-3">
                    <h4 className="text-[12px] font-bold text-brand-primary">{row.label}</h4>
                    <span className="text-[10px] font-semibold text-brand-teal">{changeLabels[row.changeType] || '未知'}</span>
                  </div>
                  <div className="mt-3 grid gap-2 text-[11px] leading-relaxed">
                    <p className="whitespace-pre-wrap break-words rounded-xl bg-brand-redSubtle/60 px-3 py-2 text-brand-secondary">
                      <span className="mr-2 text-[9px] font-bold text-brand-red">原</span>{displayValue(row.before)}
                    </p>
                    <p className="whitespace-pre-wrap break-words rounded-xl bg-brand-tealSubtle px-3 py-2 text-brand-primary">
                      <span className="mr-2 text-[9px] font-bold text-brand-teal">新</span>{displayValue(row.after)}
                    </p>
                  </div>
                </article>
              ))}
            </div>
          </>
        )}
      </div>
    </details>
  );
}
