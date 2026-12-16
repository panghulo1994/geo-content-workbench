import React, { useState, useEffect } from 'react';
import { useKbLlmConfig, fetcher } from '../../api/fetcher';
import Button from '../ui/Button';
import { Settings, Save, Key, Globe, Cpu } from 'lucide-react';
import { toast } from 'sonner';

export default function KbSettings() {
  const { data: config, mutate } = useKbLlmConfig();
  const [baseUrl, setBaseUrl] = useState('');
  const [model, setModel] = useState('');
  const [apiKey, setApiKey] = useState('');
  const [testing, setTesting] = useState(false);
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    if (config) {
      setBaseUrl(config.base_url || 'https://api.deepseek.com/v1');
      setModel(config.model || 'deepseek-chat');
    }
  }, [config]);

  const handleTestConnection = async () => {
    setTesting(true);
    try {
      const res = (await fetcher('/api/kb/llm/test', {
        method: 'POST',
        body: JSON.stringify({
          base_url: baseUrl,
          model,
          api_key: apiKey || undefined,
        }),
      })) as { ok?: boolean; message?: string };

      if (res.ok) {
        toast.success(res.message || '大模型连通性测试成功！');
      } else {
        toast.error(res.message || '连通性测试未通过');
      }
    } catch (err: unknown) {
      toast.error(err instanceof Error ? err.message : '连接测试失败');
    } finally {
      setTesting(false);
    }
  };

  const handleSaveConfig = async (e: React.FormEvent) => {
    e.preventDefault();
    setSaving(true);
    try {
      await fetcher('/api/kb/llm/config', {
        method: 'POST',
        body: JSON.stringify({
          base_url: baseUrl,
          model,
          api_key: apiKey || undefined,
        }),
      });
      toast.success('大模型设置已成功保存！');
      await mutate();
    } catch (err: unknown) {
      toast.error(err instanceof Error ? err.message : '保存设置失败');
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="space-y-6">
      <div className="flex items-center gap-2">
        <div className="flex h-8 w-8 items-center justify-center rounded-xl bg-purple-500/10 text-purple-600 dark:text-purple-400">
          <Settings size={16} />
        </div>
        <div>
          <h3 className="text-sm font-bold text-brand-primary">知识库大模型与底层配置</h3>
          <p className="text-xs text-brand-tertiary">
            配置知识库 AI 识别、整理、质检及 RAG 问答所使用的大语言模型
          </p>
        </div>
      </div>

      <div className="rounded-[22px] border border-brand-ink/5 bg-brand-surface p-6 shadow-[0_8px_30px_rgba(0,0,0,0.02)]">
        <form onSubmit={handleSaveConfig} className="space-y-5">
          <div>
            <label className="mb-1 flex items-center gap-1.5 text-xs font-semibold text-brand-secondary">
              <Globe size={13} /> API Base URL (接口基地址)
            </label>
            <input
              type="text"
              value={baseUrl}
              onChange={(e) => setBaseUrl(e.target.value)}
              placeholder="https://api.deepseek.com/v1"
              className="w-full rounded-xl border border-brand-ink/10 bg-brand-canvas px-3.5 py-2.5 font-mono text-xs text-brand-primary focus:border-brand-teal focus:outline-none"
            />
            <p className="mt-1 text-[11px] text-brand-tertiary">
              支持 DeepSeek 官方 API 或 OpenAI 兼容接口
            </p>
          </div>

          <div>
            <label className="mb-1 flex items-center gap-1.5 text-xs font-semibold text-brand-secondary">
              <Cpu size={13} /> 模型名称 (Model Name)
            </label>
            <input
              type="text"
              value={model}
              onChange={(e) => setModel(e.target.value)}
              placeholder="deepseek-chat"
              className="w-full rounded-xl border border-brand-ink/10 bg-brand-canvas px-3.5 py-2.5 font-mono text-xs text-brand-primary focus:border-brand-teal focus:outline-none"
            />
          </div>

          <div>
            <label className="mb-1 flex items-center gap-1.5 text-xs font-semibold text-brand-secondary">
              <Key size={13} /> API Key (令牌秘钥)
            </label>
            <input
              type="password"
              value={apiKey}
              onChange={(e) => setApiKey(e.target.value)}
              placeholder={config?.masked_key ? `已配置 (${config.masked_key})，留空保持不变` : '请输入 API Key'}
              className="w-full rounded-xl border border-brand-ink/10 bg-brand-canvas px-3.5 py-2.5 font-mono text-xs text-brand-primary focus:border-brand-teal focus:outline-none"
            />
          </div>

          <div className="flex flex-wrap items-center justify-between gap-3 border-t border-brand-ink/5 pt-4">
            <Button
              variant="secondary"
              size="md"
              type="button"
              loading={testing}
              onClick={handleTestConnection}
            >
              测试模型连通性
            </Button>

            <Button variant="primary" size="md" type="submit" loading={saving}>
              <Save size={14} className="mr-1" />
              保存配置
            </Button>
          </div>
        </form>
      </div>
    </div>
  );
}
