/** Read the server's SSE data protocol without losing UTF-8 or frame boundaries.
 * The optional abort signal cancels the reader so a pending read never outlives the request. */
export async function readKbChatStream(response: Response, onReply: (reply: string) => void, signal?: AbortSignal): Promise<string> {
  const reader = response.body?.getReader();
  if (!reader) throw new Error('问答响应没有可读取的正文');
  const decoder = new TextDecoder();
  let buffer = '', reply = '', finished = false;
  const cancelReader = () => { void reader.cancel().catch(() => {}); };
  signal?.addEventListener('abort', cancelReader, { once: true });
  const consume = (frame: string) => {
    const lines = frame.split(/\r?\n/);
    const data = lines.filter(line => line.startsWith('data:')).map(line => line.slice(5).replace(/^ /, '')).join('\n');
    if (!data) return;
    if (data.trim() === '[DONE]') { finished = true; return; }
    if (lines.some(line => /^event:\s*error\s*$/.test(line)) || /^Error:\s*/.test(data)) throw new Error(data.replace(/^Error:\s*/, ''));
    reply += data.replace(/\\n/g, '\n');
    onReply(reply);
  };
  try {
    while (!finished) {
      const { done, value } = await reader.read();
      signal?.throwIfAborted();
      buffer += done ? decoder.decode() : decoder.decode(value, { stream: true });
      let boundary;
      while (!finished && (boundary = /\r?\n\r?\n/.exec(buffer))) {
        const frame = buffer.slice(0, boundary.index); buffer = buffer.slice(boundary.index + boundary[0].length); consume(frame);
      }
      if (done) { if (!finished && buffer) consume(buffer); break; }
    }
    if (!finished) throw new Error('问答流未收到完成回执，当前回答可能不完整，请核实后再使用');
    return reply;
  } finally {
    signal?.removeEventListener('abort', cancelReader);
    await reader.cancel().catch(() => {});
    reader.releaseLock();
  }
}
