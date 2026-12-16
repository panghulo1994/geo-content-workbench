import React from 'react';

interface ErrorBoundaryProps {
  children: React.ReactNode;
}

interface ErrorBoundaryState {
  hasError: boolean;
}

export default class ErrorBoundary extends React.Component<
  ErrorBoundaryProps,
  ErrorBoundaryState
> {
  state: ErrorBoundaryState = { hasError: false };

  static getDerivedStateFromError(): ErrorBoundaryState {
    return { hasError: true };
  }

  componentDidCatch(error: Error, errorInfo: React.ErrorInfo): void {
    console.error('应用渲染异常', error, errorInfo);
  }

  render(): React.ReactNode {
    if (this.state.hasError) {
      return (
        <main className="min-h-screen bg-[#F3F5F4] px-6 py-16">
          <section
            className="mx-auto max-w-md rounded-2xl border border-slate-200 bg-white p-8 text-center shadow-sm"
            role="alert"
          >
            <h1 className="text-xl font-semibold text-slate-900">页面暂时出了点问题</h1>
            <p className="mt-3 text-sm leading-6 text-slate-600">
              请刷新页面后重试，未保存的内容可能需要重新填写。
            </p>
            <button
              className="mt-6 rounded-lg bg-slate-900 px-5 py-2.5 text-sm font-medium text-white hover:bg-slate-700"
              type="button"
              onClick={() => window.location.reload()}
            >
              刷新重试
            </button>
          </section>
        </main>
      );
    }

    return this.props.children;
  }
}
