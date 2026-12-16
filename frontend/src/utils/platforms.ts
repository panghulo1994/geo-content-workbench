/**
 * 平台品牌元数据：图标字形 + 品牌色渐变。
 * 平台选择卡片与多平台交付预览卡共用，保证全系统视觉一致。
 */

export type PlatformMeta = {
  code: string;
  label: string;
  /** 色块中的字形（无版权风险，后续可换 SVG logo） */
  glyph: string;
  /** 品牌色渐变（图标色块背景） */
  tile: string;
};

export const platformMeta: Record<string, PlatformMeta> = {
  wechat: {
    code: 'wechat',
    label: '公众号',
    glyph: '公',
    tile: 'linear-gradient(135deg, #0BBF4E 0%, #07C160 100%)',
  },
  toutiao_long: {
    code: 'toutiao_long',
    label: '头条号长文',
    glyph: '头',
    tile: 'linear-gradient(135deg, #FF5A4D 0%, #E33E33 100%)',
  },
  toutiao_micro: {
    code: 'toutiao_micro',
    label: '微头条',
    glyph: '微',
    tile: 'linear-gradient(135deg, #FF7A45 0%, #F04142 100%)',
  },
  douyin: {
    code: 'douyin',
    label: '抖音',
    glyph: '抖',
    tile: 'linear-gradient(135deg, #2B2F44 0%, #161823 100%)',
  },
  kuaishou: {
    code: 'kuaishou',
    label: '快手',
    glyph: '快',
    tile: 'linear-gradient(135deg, #FF7A1A 0%, #FF4906 100%)',
  },
  bilibili: {
    code: 'bilibili',
    label: 'B站',
    glyph: 'B',
    tile: 'linear-gradient(135deg, #FB8AAB 0%, #FB7299 100%)',
  },
  channels: {
    code: 'channels',
    label: '视频号',
    glyph: '视',
    tile: 'linear-gradient(135deg, #1ABE6B 0%, #0E8A50 100%)',
  },
  baijiahao: {
    code: 'baijiahao',
    label: '百家号',
    glyph: '百',
    tile: 'linear-gradient(135deg, #3D7EFF 0%, #2468F2 100%)',
  },
  zhihu: {
    code: 'zhihu',
    label: '知乎',
    glyph: '知',
    tile: 'linear-gradient(135deg, #1772F6 0%, #0066FF 100%)',
  },
  xiaohongshu: {
    code: 'xiaohongshu',
    label: '小红书',
    glyph: '红',
    tile: 'linear-gradient(135deg, #FF4D4F 0%, #FF2442 100%)',
  },
};

export function getPlatformMeta(code: string): PlatformMeta {
  return (
    platformMeta[code] || {
      code,
      label: code,
      glyph: code.slice(0, 1).toUpperCase(),
      tile: 'linear-gradient(135deg, #5B6B63 0%, #3A4740 100%)',
    }
  );
}
