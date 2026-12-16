import { useState, useRef, useEffect } from 'react';
import { requestJson, isRequestTimeoutError } from '../../api/request';
import { useKbExtensions } from '../../api/fetcher';
import Button from '../ui/Button';
import { UploadCloud, FolderUp, File, X, CheckCircle, AlertCircle, Loader2 } from 'lucide-react';
import { toast } from 'sonner';

const INDUSTRY_OPTIONS = [
  { value: 'general', label: '当前画像' },
  { value: 'auto', label: 'AI 自动识别' },
];

// 单批次并发上传文件数（每批 8 个文件，既防单包过大超时，又兼顾并发吞吐）
const BATCH_SIZE = 8;
const MAX_CONCURRENT_BATCHES = 2;

export default function FileUpload({ onUploadSuccess }: { onUploadSuccess?: () => void }) {
  const { data: extData } = useKbExtensions();
  const [selectedIndustry, setSelectedIndustry] = useState('general');
  const [dragOver, setDragOver] = useState(false);
  const [uploading, setUploading] = useState(false);
  const [selectedFiles, setSelectedFiles] = useState<File[]>([]);
  const [uploadProgress, setUploadProgress] = useState<{
    total: number;
    current: number;
    success: number;
    failed: number;
  } | null>(null);

  const fileInputRef = useRef<HTMLInputElement>(null);
  const folderInputRef = useRef<HTMLInputElement>(null);
  const pendingListRef = useRef<HTMLDivElement>(null);
  const uploadRef = useRef<AbortController | null>(null);

  useEffect(() => () => {
    const upload = uploadRef.current;
    uploadRef.current = null;
    upload?.abort();
  }, []);

  useEffect(() => {
    if (selectedFiles.length > 0) {
      pendingListRef.current?.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
    }
  }, [selectedFiles.length]);

  const supportedExts = extData?.extensions || [
    '.pdf',
    '.docx',
    '.doc',
    '.txt',
    '.md',
    '.xlsx',
    '.xls',
  ];

  const handleFileSelection = (files: FileList | null) => {
    if (!files || files.length === 0) return;
    const fileArray = Array.from(files);
    setSelectedFiles((prev) => [...prev, ...fileArray]);
  };

  const handleDrop = (e: React.DragEvent) => {
    e.preventDefault();
    setDragOver(false);
    handleFileSelection(e.dataTransfer.files);
  };

  const handleRemoveFile = (index: number) => {
    setSelectedFiles((prev) => prev.filter((_, i) => i !== index));
  };

  // 单批次上传辅助函数
  const uploadChunk = async (chunk: File[], signal: AbortSignal): Promise<number> => {
    const formData = new FormData();
    chunk.forEach((file) => {
      formData.append('files', file);
    });
    if (selectedIndustry !== 'auto') {
      formData.append('industry', selectedIndustry);
    }

    const result = await requestJson('/api/kb/upload', {
      method: 'POST',
      body: formData,
      signal,
    });
    return Number(result.uploaded_count ?? chunk.length);
  };

  // 批量并发切片上传
  const handleStartUpload = async () => {
    if (uploadRef.current) return;
    if (selectedFiles.length === 0) {
      toast.error('请先选择需要上传的文件');
      return;
    }

    const upload = new AbortController();
    uploadRef.current = upload;
    const isCurrent = () => uploadRef.current === upload;
    let timedOut = false;
    setUploading(true);
    const totalFiles = selectedFiles.length;
    let completedCount = 0;
    let successCount = 0;
    let failedCount = 0;

    setUploadProgress({
      total: totalFiles,
      current: 0,
      success: 0,
      failed: 0,
    });

    // 1. 将所有文件切分成若干个小批次
    const chunks: File[][] = [];
    for (let i = 0; i < selectedFiles.length; i += BATCH_SIZE) {
      chunks.push(selectedFiles.slice(i, i + BATCH_SIZE));
    }

    // 2. 并发队列处理器
    let chunkIndex = 0;
    const executeWorker = async () => {
      while (!upload.signal.aborted && chunkIndex < chunks.length) {
        const currentChunkIdx = chunkIndex++;
        const chunk = chunks[currentChunkIdx];
        try {
          const uploaded = await uploadChunk(chunk, upload.signal);
          if (isCurrent() && !upload.signal.aborted) successCount += uploaded;
        } catch (error) {
          if (isRequestTimeoutError(error)) {
            timedOut = true;
            // Stop future batches and outstanding peers; never retry a doubtful upload.
            upload.abort(error);
          } else if (!upload.signal.aborted) {
            failedCount += chunk.length;
          }
        } finally {
          completedCount += chunk.length;
          if (isCurrent() && !upload.signal.aborted) setUploadProgress({
            total: totalFiles,
            current: Math.min(completedCount, totalFiles),
            success: successCount,
            failed: failedCount,
          });
        }
      }
    };

    try {
      const workers = Array.from(
        { length: Math.min(MAX_CONCURRENT_BATCHES, chunks.length) },
        () => executeWorker(),
      );
      await Promise.all(workers);
      if (!isCurrent()) return;
      if (timedOut) {
        toast.warning('上传请求超时，后台可能仍会完成；已停止后续批次，请刷新知识库核对实际结果，勿直接重复上传。');
        return;
      }

      if (successCount > 0) {
        toast.success(
          `批量上传完成：成功上传 ${successCount} 份文件${
            failedCount > 0 ? `（${failedCount} 份失败）` : ''
          }，已推入 AI 流水线！`,
        );
        setSelectedFiles([]);
        onUploadSuccess?.();
      } else {
        toast.error(`批量上传失败，请检查知识库后端是否在线`);
      }
    } catch (err: unknown) {
      if (isCurrent()) toast.error(err instanceof Error ? err.message : '上传发生异常');
    } finally {
      if (isCurrent()) {
        uploadRef.current = null;
        setUploading(false);
        setUploadProgress(null);
      }
    }
  };

  return (
    <div className="space-y-6">
      {/* 行业预选 */}
      <div className="rounded-[22px] border border-brand-ink/5 bg-brand-surface p-6 shadow-[0_8px_30px_rgba(0,0,0,0.02)]">
        <div className="mb-3 flex items-center justify-between">
          <div>
            <h4 className="text-sm font-bold text-brand-primary">1. 预选所属行业分类</h4>
            <p className="text-xs text-brand-tertiary">
              若选“自动识别”，AI 将在识别阶段根据文件正文自动判断
            </p>
          </div>
        </div>

        <div className="flex flex-wrap gap-2">
          {INDUSTRY_OPTIONS.map((opt) => (
            <button
              key={opt.value}
              onClick={() => setSelectedIndustry(opt.value)}
              className={`rounded-xl px-3.5 py-2 text-xs font-bold transition-all ${
                selectedIndustry === opt.value
                  ? 'bg-brand-teal text-white shadow-xs'
                  : 'border border-brand-ink/6 bg-brand-canvas text-brand-secondary hover:text-brand-primary'
              }`}
            >
              {opt.label}
            </button>
          ))}
        </div>
      </div>

      {/* 拖拽上传区域 */}
      <div
        onDragOver={(e) => {
          e.preventDefault();
          setDragOver(true);
        }}
        onDragLeave={() => setDragOver(false)}
        onDrop={handleDrop}
        className={`flex flex-col items-center justify-center rounded-[22px] border-2 border-dashed py-8 px-10 text-center transition-all ${
          dragOver
            ? 'border-brand-teal bg-brand-tealSubtle/30'
            : 'border-brand-ink/10 bg-brand-surface hover:border-brand-teal/40'
        }`}
      >
        <input
          ref={fileInputRef}
          type="file"
          multiple
          className="hidden"
          onChange={(e) => handleFileSelection(e.target.files)}
        />
        {/* 文件夹上传 */}
        <input
          ref={folderInputRef}
          type="file"
          // @ts-expect-error webkitdirectory is standard in browsers
          webkitdirectory=""
          className="hidden"
          onChange={(e) => handleFileSelection(e.target.files)}
        />

        <div className="flex h-14 w-14 items-center justify-center rounded-2xl bg-brand-tealSubtle text-brand-teal mb-3">
          <UploadCloud size={28} />
        </div>

        <h4 className="text-sm font-bold text-brand-primary">拖拽文件到这里，或点击选择</h4>
        <p className="mt-1.5 text-xs text-brand-tertiary">
          支持多选与整目录拖入，格式：{supportedExts.join('、')}，单个文件最大 100MB
        </p>

        <div className="mt-5 flex flex-wrap items-center justify-center gap-3">
          <Button
            variant="primary"
            size="md"
            onClick={() => fileInputRef.current?.click()}
          >
            <File size={14} className="mr-1.5" />
            选择单文件/批量多文件
          </Button>

          <Button
            variant="secondary"
            size="md"
            onClick={() => folderInputRef.current?.click()}
          >
            <FolderUp size={14} className="mr-1.5" />
            上传整目录文件夹 (一键导入)
          </Button>
        </div>
      </div>

      {/* 待上传清单与批量上传进度 */}
      {selectedFiles.length > 0 && (
        <div
          ref={pendingListRef}
          className="rounded-[22px] border border-brand-ink/5 bg-brand-surface p-6 shadow-[0_8px_30px_rgba(0,0,0,0.02)]"
        >
          <div className="mb-4 flex items-center justify-between">
            <div className="flex items-center gap-2">
              <h4 className="text-sm font-bold text-brand-primary">
                已选待传清单 ({selectedFiles.length} 份)
              </h4>
              <span className="text-[11px] rounded-full bg-brand-tealSubtle px-2 py-0.5 font-bold text-brand-teal">
                支持并发扩容切片上传
              </span>
            </div>
            {!uploading && (
              <button
                onClick={() => setSelectedFiles([])}
                className="text-xs text-brand-red hover:underline"
              >
                清空全部
              </button>
            )}
          </div>

          {/* 实时上传进度条 */}
          {uploadProgress && (
            <div className="mb-4 rounded-xl border border-brand-teal/20 bg-brand-tealSubtle/30 p-4">
              <div className="flex items-center justify-between text-xs font-bold text-brand-primary mb-2">
                <span className="flex items-center gap-1.5">
                  <Loader2 size={14} className="animate-spin text-brand-teal" />
                  正在批量并发上传... ({uploadProgress.current} / {uploadProgress.total})
                </span>
                <span className="font-mono text-brand-teal">
                  {Math.round((uploadProgress.current / uploadProgress.total) * 100)}%
                </span>
              </div>
              <div className="h-2 w-full overflow-hidden rounded-full bg-brand-ink/10">
                <div
                  className="h-full bg-brand-teal transition-all duration-300 rounded-full"
                  style={{
                    width: `${Math.round((uploadProgress.current / uploadProgress.total) * 100)}%`,
                  }}
                />
              </div>
              <div className="mt-2 flex items-center gap-4 text-[11px] text-brand-secondary">
                <span className="flex items-center gap-1 text-emerald-600">
                  <CheckCircle size={12} /> 成功: {uploadProgress.success}
                </span>
                {uploadProgress.failed > 0 && (
                  <span className="flex items-center gap-1 text-rose-500">
                    <AlertCircle size={12} /> 失败: {uploadProgress.failed}
                  </span>
                )}
              </div>
            </div>
          )}

          <div className="max-h-60 space-y-2 overflow-y-auto custom-scrollbar pr-1">
            {selectedFiles.map((file, idx) => (
              <div
                key={idx}
                className="flex items-center justify-between rounded-xl border border-brand-ink/5 bg-brand-canvas/40 p-3"
              >
                <div className="flex items-center gap-2.5 min-w-0">
                  <File size={14} className="text-brand-teal shrink-0" />
                  <span className="truncate text-xs font-semibold text-brand-primary" title={file.name}>
                    {file.name}
                  </span>
                  <span className="text-[11px] text-brand-tertiary font-mono shrink-0">
                    {(file.size / 1024).toFixed(1)} KB
                  </span>
                </div>
                {!uploading && (
                  <button
                    onClick={() => handleRemoveFile(idx)}
                    className="text-brand-tertiary hover:text-brand-red ml-2"
                  >
                    <X size={14} />
                  </button>
                )}
              </div>
            ))}
          </div>

          <div className="mt-5 flex items-center justify-between">
            <p className="text-xs text-brand-tertiary">
              已自动切分并发批次（每批 {BATCH_SIZE} 份），上传完成后将直接推入 AI 流水线
            </p>
            <Button
              variant="primary"
              size="lg"
              loading={uploading}
              onClick={handleStartUpload}
            >
              <UploadCloud size={16} className="mr-1.5" />
              {uploading
                ? `上传中 (${uploadProgress?.current || 0}/${selectedFiles.length})...`
                : `开始批量上传 (${selectedFiles.length} 份)`}
            </Button>
          </div>
        </div>
      )}
    </div>
  );
}
