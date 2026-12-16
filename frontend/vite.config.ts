import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';
import UnoCSS from 'unocss/vite';

// Route API traffic through the local control service; GEO and browser services stay private.
const backendTarget = process.env.VITE_BACKEND_TARGET || 'http://127.0.0.1:8788';

const apiProxy = {
  '/api': {
    target: backendTarget,
    changeOrigin: true,
    configure(proxy) {
      proxy.on('proxyReq', (proxyRequest) => {
        proxyRequest.setHeader('origin', backendTarget);
      });
    },
  },
};

export default defineConfig({
  base: process.env.TAX_AGENTS_WEB_BASE || '/',
  plugins: [react(), UnoCSS()],
  server: {
    proxy: apiProxy,
  },
  preview: {
    proxy: apiProxy,
  },
});
