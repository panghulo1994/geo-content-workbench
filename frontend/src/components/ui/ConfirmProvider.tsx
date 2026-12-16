import * as Dialog from '@radix-ui/react-dialog';
import { AlertTriangle } from 'lucide-react';
import {
  createContext,
  useCallback,
  useContext,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from 'react';

/**
 * 应用内二次确认。
 *
 * 不用 `window.confirm`：原生对话框在桌面壳（assistant-desktop / Electron）和
 * 内置浏览器里可能根本不显示（用户看到「点了没动静」），也无法被自动化接管，
 * 于是「已确认」和「没看到弹窗」在页面上完全不可区分。
 *
 * 这里渲染真实 DOM，带稳定的 `data-testid`，人和工具都能看见、能点。
 */

export type ConfirmRequest = {
  title?: string;
  message: string;
  confirmLabel?: string;
  cancelLabel?: string;
  tone?: 'default' | 'danger';
};

export type ConfirmFn = (request: string | ConfirmRequest) => Promise<boolean>;

const ConfirmContext = createContext<ConfirmFn | null>(null);

function normalize(request: string | ConfirmRequest): ConfirmRequest {
  return typeof request === 'string' ? { message: request } : request;
}

export function ConfirmProvider({ children }: { children: ReactNode }) {
  const [pending, setPending] = useState<ConfirmRequest | null>(null);
  const resolveRef = useRef<((accepted: boolean) => void) | null>(null);

  const settle = useCallback((accepted: boolean) => {
    const resolve = resolveRef.current;
    resolveRef.current = null;
    setPending(null);
    resolve?.(accepted);
  }, []);

  const confirm = useCallback<ConfirmFn>((request) => {
    // 同一时刻只允许一个确认框：前一个未决时直接判为取消，绝不静默放行。
    const previous = resolveRef.current;
    resolveRef.current = null;
    previous?.(false);
    setPending(normalize(request));
    return new Promise<boolean>((resolve) => {
      resolveRef.current = resolve;
    });
  }, []);

  const value = useMemo(() => confirm, [confirm]);
  const danger = pending?.tone === 'danger';

  return (
    <ConfirmContext.Provider value={value}>
      {children}
      <Dialog.Root
        open={pending !== null}
        onOpenChange={(open) => {
          if (!open) settle(false);
        }}
      >
        <Dialog.Portal>
          <Dialog.Overlay className="fixed inset-0 z-[60] bg-black/40 backdrop-blur-[2px]" />
          <Dialog.Content
            data-testid="confirm-dialog"
            className="fixed left-1/2 top-1/2 z-[61] w-[min(520px,92vw)] -translate-x-1/2 -translate-y-1/2 rounded-xl border border-brand-ink/10 bg-brand-surface p-5 shadow-2xl focus:outline-none"
            aria-describedby="confirm-dialog-message"
          >
            <div className="flex items-start gap-2">
              <AlertTriangle
                size={17}
                className={danger ? 'mt-0.5 shrink-0 text-rose-600' : 'mt-0.5 shrink-0 text-brand-teal'}
              />
              <Dialog.Title className="text-[14px] font-bold text-brand-primary">
                {pending?.title ?? '请确认这次操作'}
              </Dialog.Title>
            </div>
            <p
              id="confirm-dialog-message"
              data-testid="confirm-dialog-message"
              className="mt-3 whitespace-pre-wrap text-[12px] leading-relaxed text-brand-secondary"
            >
              {pending?.message ?? ''}
            </p>
            <div className="mt-5 flex justify-end gap-2">
              <button
                type="button"
                data-testid="confirm-cancel"
                className="inline-flex items-center rounded-lg border border-brand-ink/10 px-3 py-2 text-[12px] font-medium text-brand-secondary cursor-pointer"
                onClick={() => settle(false)}
              >
                {pending?.cancelLabel ?? '取消'}
              </button>
              <button
                type="button"
                data-testid="confirm-accept"
                className={`inline-flex items-center rounded-lg px-3 py-2 text-[12px] font-semibold text-white cursor-pointer ${danger ? 'bg-rose-600' : 'bg-brand-teal'}`}
                onClick={() => settle(true)}
              >
                {pending?.confirmLabel ?? '确认执行'}
              </button>
            </div>
          </Dialog.Content>
        </Dialog.Portal>
      </Dialog.Root>
    </ConfirmContext.Provider>
  );
}

export function useConfirm(): ConfirmFn {
  const confirm = useContext(ConfirmContext);
  if (!confirm) {
    throw new Error('useConfirm 必须在 ConfirmProvider 内使用');
  }
  return confirm;
}
