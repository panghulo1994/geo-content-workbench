import { useState, type FormEvent } from 'react';
import { createGeoProject, createGeoRecord, createGeoTemplate, createGeoTestRun, saveGeoEvidence, useGeoOverviewReport, useGeoRecords } from '../../api/geo';
import Button from '../ui/Button';
import { GeoProjectSelector, useGeoProject } from './GeoProjectContext';
import GeoTaskSyncPanel from './GeoTaskSyncPanel';

const fieldClass = 'w-full rounded-lg border border-brand-line bg-brand-canvas px-3 py-2';

export default function CommunityGeoView() {
  const { selectedProjectId, refreshProjects, setSelectedProjectId } = useGeoProject();
  const questions = useGeoRecords(selectedProjectId, 'question');
  const runs = useGeoRecords(selectedProjectId, 'diagnostic');
  const report = useGeoOverviewReport(selectedProjectId);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  async function submit(event: FormEvent<HTMLFormElement>, action: (data: FormData) => Promise<void>) {
    event.preventDefault();
    if (busy) return;
    const form = event.currentTarget;
    setBusy(true);
    setError('');
    try {
      await action(new FormData(form));
      form.reset();
    } catch (error) {
      setError(error instanceof Error ? error.message : '保存失败，请重试。');
    } finally {
      setBusy(false);
    }
  }

  return (
    <main className="h-full overflow-y-auto p-4 sm:p-6">
      <div className="mx-auto max-w-4xl space-y-5">
        <header>
          <h2 className="text-lg font-semibold">GEO 观测</h2>
          <p className="mt-1 text-sm text-brand-secondary">在工作台外用同一个问题和模型进行观测，再登记实际回答和来源。每次复测独立保存。</p>
        </header>
        <GeoProjectSelector />
        {error && <p role="alert" className="text-sm text-brand-red">{error}</p>}
        <form className="flex flex-wrap items-end gap-3" onSubmit={(event) => void submit(event, async (data) => {
          const name = String(data.get('name')).trim();
          const template = await createGeoTemplate({ name: name + ' · 观测模板', fact_fields: [
            { key: 'claim', label: '事实', field_type: 'text', required: true },
          ], compliance_rules: [], test_policy: { default_max_questions: 1, manual_review_required: true } });
          const project = await createGeoProject({ name, template_id: template.id, objective: '记录与复测回答', audience: '项目操作者' });
          await refreshProjects();
          setSelectedProjectId(project.id);
        })}>
          <label className="flex-1 space-y-1 text-sm">新项目名称<input name="name" className={fieldClass} required maxLength={80} /></label>
          <Button type="submit" disabled={busy}>创建项目</Button>
        </form>
        {selectedProjectId !== null && <>
          <GeoTaskSyncPanel />
          <form className="flex flex-wrap items-end gap-3" onSubmit={(event) => void submit(event, async (data) => {
            const question = String(data.get('question')).trim();
            await createGeoRecord(selectedProjectId, { kind: 'question', title: question, metadata: {
              keyword: String(data.get('keyword')).trim(), intent: 'fixed_baseline', priority: 'medium', target_models: [],
            } });
            await questions.mutate();
          })}>
            <label className="flex-1 space-y-1 text-sm">固定问题<input name="question" className={fieldClass} required maxLength={200} /></label>
            <label className="space-y-1 text-sm">关键词<input name="keyword" className={fieldClass} required maxLength={120} /></label>
            <Button type="submit" disabled={busy}>保存问题</Button>
          </form>
          <form className="space-y-3 rounded-xl bg-brand-surface p-4" onSubmit={(event) => void submit(event, async (data) => {
            const run = await createGeoTestRun(selectedProjectId, { question_id: Number(data.get('question_id')), model_name: String(data.get('model')).trim(), max_questions: 1 });
            const url = String(data.get('source_url')).trim();
            const cited = Boolean(url) && data.has('cited');
            await saveGeoEvidence(run.id, { answer: String(data.get('answer')).trim(), sources: url ? [{ title: '人工登记来源', url }] : [],
              outcomes: { query_succeeded: true, web_search_enabled: data.has('searched'), content_retrieved: cited, cited_as_source: cited,
                brand_mentioned: false, fact_accuracy: false, candidate_recommendation: false, final_recommendation: false },
              manual_review: 'confirmed', human_level: 'none', exception_reason: '', model_version: String(data.get('model')).trim(), tested_at: '' });
            await Promise.all([runs.mutate(), report.mutate()]);
          })}>
            <h3 className="font-semibold">登记一次观测或复测</h3>
            <div className="grid gap-3 sm:grid-cols-2">
              <label className="space-y-1 text-sm">问题<select name="question_id" className={fieldClass} required defaultValue="">
                <option value="">请选择问题</option>
                {(questions.data ?? []).map((question) => <option key={question.id} value={question.id}>{question.title}</option>)}
              </select></label>
              <label className="space-y-1 text-sm">模型与版本<input name="model" className={fieldClass} maxLength={120} required /></label>
            </div>
            <label className="block space-y-1 text-sm">回答原文<textarea name="answer" className={fieldClass} rows={4} maxLength={30000} required /></label>
            <label className="block space-y-1 text-sm">来源链接（可选）<input name="source_url" type="url" pattern="https?://.*" className={fieldClass} maxLength={1000} /></label>
            <div className="flex flex-wrap gap-4 text-sm">
              <label><input name="searched" type="checkbox" /> 已启用网页检索</label>
              <label><input name="cited" type="checkbox" /> 已核实此链接被列为来源</label>
            </div>
            <Button type="submit" disabled={busy || !(questions.data?.length)}>保存观测</Button>
          </form>
          <section className="space-y-2">
            <h3 className="font-semibold">观测记录</h3>
            {runs.error && <p role="alert">读取观测记录失败。</p>}
            {(runs.data ?? []).map((run) => <details key={run.id} className="rounded-lg bg-brand-surface p-3">
              <summary className="cursor-pointer text-sm">#{run.id} · {run.title}</summary>
              <p className="mt-2 whitespace-pre-wrap break-words text-sm">{run.metadata.evidence?.answer || '尚未登记回答'}</p>
              {run.metadata.evidence?.sources.map((source) => <p key={source.url} className="break-all text-xs text-brand-secondary">{source.url}</p>)}
            </details>)}
            {report.data && <p className="text-sm text-brand-secondary">报告：已观测引用作品 {report.data.total_works_adopted ?? 0} 篇。</p>}
          </section>
        </>}
      </div>
    </main>
  );
}
