import * as Dialog from '@radix-ui/react-dialog';
import { X } from 'lucide-react';
import type { ReactNode } from 'react';

/**
 * 右侧滑出抽屉（Radix Dialog 封装），带焦点管理和 Esc 关闭。
 */
export default function Drawer({
  open,
  onOpenChange,
  title,
  width = 420,
  children,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  title: ReactNode;
  width?: number;
  children: ReactNode;
}) {
  return (
    <Dialog.Root open={open} onOpenChange={onOpenChange}>
      <Dialog.Portal>
        <Dialog.Overlay className="fixed inset-0 z-40 bg-black/30 backdrop-blur-[2px] data-[state=open]:animate-[fade-in_150ms_ease-out]" />
        <Dialog.Content
          className="fixed right-0 top-0 z-50 flex h-full flex-col bg-brand-surface shadow-2xl border-l border-brand-ink/8 data-[state=open]:animate-[slide-in-right_200ms_ease-out] focus:outline-none"
          style={{ width, maxWidth: '92vw' }}
          aria-describedby={undefined}
        >
          <div className="flex flex-none items-center justify-between border-b border-brand-ink/6 px-5 py-4">
            <Dialog.Title className="text-[14px] font-semibold tracking-tight text-brand-primary">
              {title}
            </Dialog.Title>
            <Dialog.Close
              className="grid h-8 w-8 place-items-center rounded-lg text-brand-tertiary hover:bg-brand-ink/5 hover:text-brand-primary transition-colors cursor-pointer"
              aria-label="关闭"
            >
              <X size={16} />
            </Dialog.Close>
          </div>
          <div className="flex-1 overflow-y-auto custom-scrollbar">{children}</div>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}
