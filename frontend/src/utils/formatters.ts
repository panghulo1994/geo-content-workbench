export const platformLabels: Record<string, string> = {
  wechat: '公众号',
  toutiao_long: '头条号长文',
  toutiao_micro: '微头条',
  kuaishou: '快手',
  bilibili: 'B站',
  douyin: '抖音',
  channels: '视频号',
  baijiahao: '百家号',
  zhihu: '知乎',
  xiaohongshu: '小红书',
};

export const selectablePlatformCodes = [
  'wechat',
  'toutiao_long',
  'toutiao_micro',
  'douyin',
  'kuaishou',
  'bilibili',
  'channels',
  'baijiahao',
  'zhihu',
] as const;

export const firstCommentDefaultSkipPlatformCodes = [
  'wechat',
  'channels',
  'xiaohongshu',
] as const;

const taskStatusLabels: Record<string, string> = {
  pending: '未开始',
  created: '已创建',
  ready: '待运行',
  running: '运行中',
  waiting_human: '等待人工确认',
  waiting_input: '等待补充资料',
  needs_revision: '已退回修改',
  blocked: '已阻断',
  completed: '已完成',
  cancelled: '已取消',
};

export function labelTaskStatus(status: string) {
  return taskStatusLabels[status] || status;
}

export function labelTargetPlatforms(platforms: string[]) {
  if (!Array.isArray(platforms) || !platforms.length) return '未选择平台';
  return platforms.map((platform) => platformLabels[platform] || platform).join(' · ');
}

export function formatTimestamp(value: string | undefined, { includeYear = true } = {}) {
  if (!value) return includeYear ? '未知' : '更新时间未知';
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return String(value);
  return new Intl.DateTimeFormat('zh-CN', {
    ...(includeYear ? { year: 'numeric' as const } : {}),
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  }).format(date);
}
