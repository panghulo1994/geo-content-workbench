import React from 'react';
import ReactDOM from 'react-dom/client';
import App from './App';
import AiNativePreview from './components/preview/AiNativePreview';
import { isAiNativePreview } from './components/preview/previewRoute';
import ErrorBoundary from './components/ui/ErrorBoundary';
import { applyTheme, resolveInitialTheme } from './theme';
import { applyFocusMode, resolveInitialFocusMode } from './utils/focusMode';
import '@unocss/reset/tailwind.css';
import 'virtual:uno.css';
import './assets/global.css';

// 首屏前应用主题与视窗密度，避免浅色闪白或布局闪烁
applyTheme(resolveInitialTheme());
applyFocusMode(resolveInitialFocusMode());

const previewMode = import.meta.env.DEV
  && ['127.0.0.1', 'localhost', '::1'].includes(window.location.hostname)
  && isAiNativePreview(window.location.search);

ReactDOM.createRoot(document.getElementById('root')!).render(
  <React.StrictMode>
    <ErrorBoundary>
      {previewMode ? <AiNativePreview /> : <App />}
    </ErrorBoundary>
  </React.StrictMode>,
);
