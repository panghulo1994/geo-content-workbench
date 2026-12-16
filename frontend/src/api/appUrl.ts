/** Resolve backend links against Vite's deployment path without changing origin. */
export function appUrl(url: string, base: string = import.meta.env?.BASE_URL || '/'): string {
  if (!base.startsWith('/') || base.startsWith('//') || /[?#\\]/.test(base)
    || base.split('/').some((part) => part === '.' || part === '..')) {
    throw new Error('Invalid app base path');
  }
  const prefix = base.endsWith('/') ? base.slice(0, -1) : base;
  if (url.startsWith('/api/') || url.startsWith('/assets/')) return `${prefix}${url}`;
  return url;
}
