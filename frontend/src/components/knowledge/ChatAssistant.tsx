import React, { useState, useRef, useEffect } from 'react';
import { withRequest } from '../../api/request';
import { Bot, X, Send, Sparkles, Loader2, BookOpen } from 'lucide-react';
import { KNOWLEDGE_PACKS } from '../../utils/profileOptions';
import { readKbChatStream } from '../../utils/kbChatStream';

type ChatMessage = {
  role: 'user' | 'assistant';
  content: string;
  sources?: string[];
};

export default function ChatAssistant({
  currentDocContext,
}: {
  currentDocContext?: { title: string; path: string; profile_id?: string };
}) {
  const [isOpen, setIsOpen] = useState(false);
  const [messages, setMessages] = useState<ChatMessage[]>([
    {
      role: 'assistant',
      content:
        '你好！我是知识库 AI 助手。你可以向我咨询任何已入库的行业法规、政策文件、企业营销方案或专业案例，我将基于知识库事实为你解答。',
    },
  ]);
  const [input, setInput] = useState('');
  const [loading, setLoading] = useState(false);
  const [profileId, setProfileId] = useState('general');
  const requestSequence = useRef(0);
  const activeRequest = useRef<AbortController | null>(null);
  const replyCompleteRef = useRef(false);
  const welcome = () => [{ role: 'assistant' as const, content: '请选择知识包后提问；回答仅依据该知识包检索资料，资料不足时保持待核实。' }];
  const linkedContext = currentDocContext && (currentDocContext.profile_id === profileId || (!currentDocContext.profile_id && profileId === 'general')) ? currentDocContext : undefined;
  const scrollRef = useRef<HTMLDivElement>(null);
  const changeProfile = (nextId: string) => {
    requestSequence.current++;
    activeRequest.current?.abort(); activeRequest.current = null;
    setProfileId(nextId); setMessages(welcome()); setInput(''); setLoading(false);
  };
  const closeChat = () => {
    const request = activeRequest.current;
    if (request && !replyCompleteRef.current) {
      setMessages((prev) => [...prev, {
        role: 'assistant',
        content: '提示：本次问答已中止，回答未完成；关闭不会自动重新提交。',
      }]);
    }
    activeRequest.current = null;
    request?.abort();
    setLoading(false);
    setIsOpen(false);
  };
  useEffect(() => () => { requestSequence.current++; activeRequest.current?.abort(); }, []);
  useEffect(() => {
    requestSequence.current++; activeRequest.current?.abort(); activeRequest.current = null;
    setMessages(welcome()); setInput(''); setLoading(false);
  }, [currentDocContext?.path, currentDocContext?.profile_id]);

  useEffect(() => {
    if (isOpen) {
      scrollRef.current?.scrollIntoView({ behavior: 'smooth' });
    }
  }, [messages, isOpen]);

  const handleSend = async (e: React.FormEvent) => {
    e.preventDefault();
    const query = input.trim();
    if (!query || loading || activeRequest.current) return;
    const sequence = ++requestSequence.current;
    const controller = new AbortController(); activeRequest.current = controller;
    replyCompleteRef.current = false;
    const current = () => requestSequence.current === sequence && !controller.signal.aborted;

    const newMessages: ChatMessage[] = [...messages, { role: 'user', content: query }];
    setMessages(newMessages);
    setInput('');
    setLoading(true);

    try {
      // 共享 transport 持有 deadline 直到 JSON/SSE 消费结束；profile_id 与跨画像竞态保护保持不变。
      await withRequest('/api/kb/chat', {
        method: 'POST',
        signal: controller.signal,
        body: JSON.stringify({
          message: query,
          profile_id: profileId,
          ...(linkedContext ? { context: { title: linkedContext.title, url: linkedContext.path } } : {}),
        }),
      }, async (response, signal) => {
        const contentType = response.headers.get('content-type') || '';
        if (contentType.includes('text/event-stream')) {
          if (current() && !signal.aborted) setMessages((prev) => [...prev, { role: 'assistant', content: '' }]);
          // readKbChatStream 在 EOF（无显式 DONE）时抛出"未收到完成回执"，保持回答未完成语义。
          await readKbChatStream(response, (reply) => {
            if (!current() || signal.aborted) return;
            setMessages((prev) => { const updated = [...prev]; updated[updated.length - 1] = { role: 'assistant', content: reply }; return updated; });
          }, signal);
          if (current() && !signal.aborted) replyCompleteRef.current = true;
        } else {
          const data = await response.json();
          if (!current() || signal.aborted) return;
          const answer = data.answer || data.reply;
          if (typeof answer !== 'string' || !answer.trim()) throw new Error('问答响应未返回有效回答，请核实后台结果');
          replyCompleteRef.current = true;
          setMessages((prev) => [
            ...prev,
            {
              role: 'assistant',
              content: answer,
              sources: data.sources,
            },
          ]);
        }
      });
    } catch (err: unknown) {
      if (!current()) return;
      setMessages((prev) => [
        ...prev,
        {
          role: 'assistant',
          content: `问答调用出错: ${err instanceof Error ? err.message : '请确认知识库后台服务是否正常运行'}`,
        },
      ]);
    } finally {
      if (requestSequence.current === sequence) { activeRequest.current = null; setLoading(false); }
    }
  };

  return (
    <>
      {/* 悬浮圆形气泡按钮 */}
      {!isOpen && (
        <button
          onClick={() => setIsOpen(true)}
          className="fixed bottom-6 right-6 z-50 flex h-14 w-14 items-center justify-center rounded-full bg-brand-teal text-white shadow-xl transition-all duration-300 hover:scale-105 hover:bg-brand-tealHover"
          title="知识库 RAG 问答助手"
        >
          <Bot size={26} />
          <span className="absolute -top-1 -right-1 flex h-4 w-4">
            <span className="animate-ping absolute inline-flex h-full w-full rounded-full bg-emerald-400 opacity-75"></span>
            <span className="relative inline-flex rounded-full h-4 w-4 bg-emerald-500"></span>
          </span>
        </button>
      )}

      {/* 展开的悬浮对话窗口 */}
      {isOpen && (
        <div className="fixed bottom-6 right-6 z-50 flex h-[580px] w-[390px] flex-col rounded-[24px] border border-brand-ink/10 bg-brand-surface shadow-2xl overflow-hidden animate-in fade-in slide-in-from-bottom-6 duration-200">
          {/* 窗口头部 */}
          <div className="flex items-center justify-between border-b border-brand-ink/6 bg-brand-canvas px-4 py-3">
            <div className="flex items-center gap-2.5">
              <div className="flex h-8 w-8 items-center justify-center rounded-xl bg-brand-tealSubtle text-brand-teal">
                <Sparkles size={16} />
              </div>
              <div>
                <h4 className="text-xs font-bold text-brand-primary">知识库 RAG 智能问答</h4>
                <p className="text-[10px] text-brand-tertiary">基于真实法规与案例库检索</p>
              </div>
            </div>
            <button
              onClick={closeChat}
              className="rounded-lg p-1.5 text-brand-tertiary hover:bg-brand-elevated hover:text-brand-primary"
            >
              <X size={16} />
            </button>
          </div>

          {/* 关联上下文提示 */}
          <label className="flex items-center gap-2 border-b border-brand-ink/6 px-4 py-2 text-[11px]">问答知识包<select aria-label="问答知识包" value={profileId} onChange={event => changeProfile(event.target.value)} className="min-w-0 flex-1 rounded-lg border border-brand-ink/10 px-2 py-1">{KNOWLEDGE_PACKS.map(pack => <option key={pack.id} value={pack.id}>{pack.label}</option>)}</select></label>
          {linkedContext && (
            <div className="flex items-center gap-1.5 bg-brand-tealSubtle/40 px-4 py-1.5 text-[11px] text-brand-teal border-b border-brand-teal/10">
              <BookOpen size={12} />
              <span className="truncate">当前关联：{linkedContext.title}</span>
            </div>
          )}

          {/* 消息滚动区 */}
          <div className="flex-1 overflow-y-auto p-4 space-y-3 custom-scrollbar bg-brand-canvas/30">
            {messages.map((msg, idx) => (
              <div
                key={idx}
                className={`flex gap-2.5 ${msg.role === 'user' ? 'justify-end' : 'justify-start'}`}
              >
                {msg.role === 'assistant' && (
                  <div className="flex h-7 w-7 shrink-0 items-center justify-center rounded-lg bg-brand-tealSubtle text-brand-teal">
                    <Bot size={14} />
                  </div>
                )}

                <div
                  className={`max-w-[85%] rounded-2xl px-3.5 py-2.5 text-xs leading-relaxed ${
                    msg.role === 'user'
                      ? 'bg-brand-teal text-white font-medium rounded-br-none'
                      : 'bg-brand-surface text-brand-primary border border-brand-ink/6 rounded-bl-none shadow-xs'
                  }`}
                >
                  <p className="whitespace-pre-wrap">{msg.content}</p>
                  {msg.sources && msg.sources.length > 0 && (
                    <div className="mt-2 border-t border-brand-ink/5 pt-1.5 text-[10px] text-brand-tertiary">
                      <span className="font-semibold text-brand-secondary">依据文档：</span>
                      {msg.sources.join('、')}
                    </div>
                  )}
                </div>
              </div>
            ))}
            {loading && (
              <div className="flex items-center gap-2 text-xs text-brand-tertiary">
                <Loader2 size={14} className="animate-spin text-brand-teal" />
                正在检索知识库法规并生成回答...
              </div>
            )}
            <div ref={scrollRef} />
          </div>

          {/* 底部输入框 */}
          <form onSubmit={handleSend} className="border-t border-brand-ink/6 bg-brand-surface p-3">
            <div className="relative">
              <input
                aria-label="知识库问题"
                type="text"
                value={input}
                onChange={(e) => setInput(e.target.value)}
                placeholder="向知识库提问，例如：研发费用加计扣除比例是多少？"
                className="w-full rounded-xl border border-brand-ink/10 bg-brand-canvas px-3.5 py-2.5 pr-10 text-xs text-brand-primary placeholder:text-brand-tertiary focus:border-brand-teal focus:outline-none"
              />
              <button
                type="submit"
                disabled={loading || !input.trim()}
                className="absolute right-1.5 top-1.5 flex h-7 w-7 items-center justify-center rounded-lg bg-brand-teal text-white hover:bg-brand-tealHover disabled:opacity-40"
              >
                <Send size={13} />
              </button>
            </div>
          </form>
        </div>
      )}
    </>
  );
}
