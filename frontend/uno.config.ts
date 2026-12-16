import { defineConfig, presetUno, presetIcons } from 'unocss';

// 颜色统一走 CSS 变量（rgba 三通道），在 global.css 里按 :root / [data-theme='dark'] 定义，
// 透明度修饰（如 bg-brand-teal/25）由 %alpha 占位符承接，深浅主题切换时自动适配。
const v = (name: string) => `rgba(var(--${name}), %alpha)`;

export default defineConfig({
  presets: [
    presetUno({ dark: 'class' }),
    presetIcons(),
  ],
  theme: {
    fontFamily: {
      sans: '"PingFang SC", "HarmonyOS Sans SC", "Microsoft YaHei UI", -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif',
      mono: '"JetBrains Mono", "Cascadia Mono", Consolas, ui-monospace, monospace',
    },
    colors: {
      brand: {
        canvas: v('brand-canvas'),
        surface: v('brand-surface'),
        elevated: v('brand-elevated'),
        subtle: v('brand-subtle'),
        inverted: v('brand-inverted'),
        primary: v('brand-primary'),
        secondary: v('brand-secondary'),
        tertiary: v('brand-tertiary'),
        faint: v('brand-faint'),
        ink: v('brand-ink'),
        teal: v('brand-teal'),
        tealHover: v('brand-teal-hover'),
        tealLight: v('brand-teal-light'),
        tealSubtle: v('brand-teal-subtle'),
        tealSoft: v('brand-teal-soft'),
        amber: v('brand-amber'),
        amberSubtle: v('brand-amber-subtle'),
        red: v('brand-red'),
        redSubtle: v('brand-red-subtle'),
        held: v('brand-held'),
        heldSubtle: v('brand-held-subtle'),
        line: v('brand-line'),
        borderStrong: v('brand-border-strong'),
        darkSurface: v('brand-dark-surface'),
        darkBorder: v('brand-dark-border'),
        glow: v('brand-glow'),
      },
    },
    boxShadow: {
      'glass': '0 12px 32px -4px rgba(15, 20, 18, 0.05), 0 3px 10px -2px rgba(15, 20, 18, 0.03)',
      'glass-hover': '0 20px 48px -10px rgba(15, 20, 18, 0.1), 0 6px 16px -4px rgba(15, 20, 18, 0.05)',
      'card-depth': '0 6px 20px -3px rgba(15, 20, 18, 0.04), 0 1px 4px rgba(15, 20, 18, 0.02)',
      'glow-teal': '0 0 28px -4px rgba(var(--brand-teal), 0.4)',
      'glow-amber': '0 0 28px -4px rgba(var(--brand-amber), 0.4)',
      'dark-card': '0 16px 40px -8px rgba(0, 0, 0, 0.35), inset 0 1px 0 rgba(255, 255, 255, 0.12)',
      'platform-card': '0 1px 2px rgba(var(--brand-ink), 0.05), 0 10px 30px -12px rgba(var(--brand-ink), 0.14)',
      'platform-card-hover': '0 4px 10px rgba(var(--brand-ink), 0.06), 0 24px 48px -16px rgba(var(--brand-ink), 0.24)',
    },
  },
  rules: [
    ['glass-panel', {
      'backdrop-filter': 'blur(24px)',
      'background': 'rgba(var(--brand-surface), 0.85)',
      'box-shadow': '0 14px 38px -6px rgba(var(--brand-ink), 0.06), inset 0 0 0 1px rgba(var(--brand-glass-line), 0.85)',
    }],
    ['glass-card', {
      'backdrop-filter': 'blur(16px)',
      'background': 'rgba(var(--brand-surface), 0.72)',
      'box-shadow': '0 8px 24px -4px rgba(var(--brand-ink), 0.05), inset 0 0 0 1px rgba(var(--brand-glass-line), 0.9)',
    }],
    ['border-subtle', {
      'border': '1px solid rgba(var(--brand-ink), 0.07)',
    }],
    ['border-glass', {
      'border': '1px solid rgba(var(--brand-glass-line), 0.65)',
    }],
    ['border-glass-dark', {
      'border': '1px solid rgba(255, 255, 255, 0.12)',
    }],
  ],
});
