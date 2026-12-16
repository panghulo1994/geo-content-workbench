import { lazy, Suspense, useEffect, useState, type FormEvent } from 'react';
import { Toaster } from 'sonner';
import { ConfirmProvider } from './components/ui/ConfirmProvider';
import { ApiError } from './api/request';
import { initSession, signInLocal, verifySession } from './api/session';
import { IS_COMMUNITY_BUILD } from './buildVariant';
import Button from './components/ui/Button';
import TaskMainStage from './components/tasks/TaskMainStage';
import { Loader2 } from 'lucide-react';

const Layout = IS_COMMUNITY_BUILD
  ? lazy(() => import('./components/layout/CommunityLayout'))
  : lazy(() => import('./CommunityUnavailable'));

function App() {
  const [sessionReady, setSessionReady] = useState(false);
  const [sessionError, setSessionError] = useState('');
  const [tokenRequired, setTokenRequired] = useState(false);
  const [signingIn, setSigningIn] = useState(false);

  useEffect(() => {
    async function connect() {
      try {
        await initSession();
      } catch (error) {
        if (!IS_COMMUNITY_BUILD || !(error instanceof ApiError) || error.status !== 401) throw error;
        // A reverse proxy cannot prove direct local access. An existing cookie is still valid.
        await verifySession();
      }
    }
    connect()
      .then(() => setSessionReady(true))
      .catch((error: unknown) => {
        if (IS_COMMUNITY_BUILD && window.isSecureContext && error instanceof ApiError && error.status === 401) {
          setTokenRequired(true);
          return;
        }
        setSessionError(error instanceof Error ? error.message : '无法建立工作台会话');
      });
  }, []);

  async function handleSignIn(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (signingIn) return;
    const form = event.currentTarget;
    const token = String(new FormData(form).get('token') ?? '').trim();
    form.reset();
    if (!token) {
      setSessionError('请输入本机访问密钥。');
      return;
    }
    setSigningIn(true);
    setSessionError('');
    try {
      await signInLocal(token);
      await verifySession();
      setSessionReady(true);
    } catch (error) {
      setSessionError(error instanceof ApiError && error.status === 401
        ? '登录未通过。请检查本机访问密钥及浏览器的 Cookie 设置。'
        : '无法建立工作台会话，请检查服务后重试。');
    } finally {
      setSigningIn(false);
    }
  }

  if (tokenRequired && !sessionReady) {
    return (
      <main className="min-h-screen flex items-center justify-center px-4 py-8">
        <form className="w-full max-w-sm rounded-xl bg-brand-surface p-6 shadow-sm space-y-4" onSubmit={handleSignIn}>
          <h1 className="text-xl font-semibold text-brand-primary">登录本地工作台</h1>
          <p id="local-token-help" className="text-sm text-brand-secondary">
            请输入项目目录下 .env 文件里的 TAX_AGENTS_API_TOKEN，用于建立本地会话。
          </p>
          <div className="space-y-1.5">
            <label htmlFor="local-token" className="block text-sm text-brand-primary">本机访问密钥</label>
            <input id="local-token" name="token" type="password" autoComplete="off" required disabled={signingIn}
              aria-describedby="local-token-help" className="w-full rounded-lg border border-brand-ink/30 bg-brand-canvas px-3 py-2 text-brand-primary" />
          </div>
          {sessionError && <p role="alert" className="text-sm text-brand-red">{sessionError}</p>}
          <Button type="submit" loading={signingIn} className="w-full">进入工作台</Button>
        </form>
      </main>
    );
  }

  if (sessionError) {
    return (
      <div className="min-h-screen flex flex-col items-center justify-center gap-2 text-brand-secondary">
        <p className="text-[15px] font-semibold text-brand-primary">无法连接后端</p>
        <p className="text-[13px]">{sessionError}</p>
        <p className="text-[12px] text-brand-tertiary mt-2">请确认工作台服务和登录状态后刷新页面</p>
      </div>
    );
  }

  if (!sessionReady) {
    return (
      <div className="min-h-screen flex items-center justify-center text-brand-tertiary text-[14px]">
        <Loader2 className="animate-spin mr-2" size={18} /> 正在连接工作台...
      </div>
    );
  }

  return (
    <ConfirmProvider>
      <>
        <Suspense fallback={<p role="status" className="p-6">正在加载工作台…</p>}><Layout>
          <TaskMainStage />
        </Layout></Suspense>
        <Toaster position="top-center" richColors closeButton toastOptions={{ style: { fontSize: 13 } }} />
      </>
    </ConfirmProvider>
  );
}

export default App;
