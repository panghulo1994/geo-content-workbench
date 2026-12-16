/**
 * 界面文案的唯一真源。
 * 阶段 / 门禁 ID 与 backend/config/workflow/*.json 保持一致，改动需同步。
 */
import { IS_COMMUNITY_BUILD } from '../buildVariant';

const standardStageLabels: Record<string, string> = {
  intake: '任务受理',
  topic_research: '选题与知识研究',
  topic_gate: '选题自动确认',
  fact_check: '事实核查',
  fact_gate: '事实核查汇总',
  outline: '大纲生成',
  outline_gate: '大纲自动确认',
  draft: '初稿写作',
  draft_gate: '初稿自动确认',
  platform_adaptation: '平台适配',
  copy_review: '文案质检',
  media_production: '媒体素材生产',
  media_review: '媒体质检',
  prefill_gate: '填充前确认',
  manual_handoff: '准备人工交付',
  safe_fill: '平台安全填充',
  fill_verify: '填充校验',
  manual_publish_gate: '最终发布人工总审',
  first_comment_gate: '自评首评确认',
  first_comment_fill: '自评首评填充',
  first_comment_publish_gate: '首评发布确认',
  data_review: '数据复盘',
  complete: '任务完成',
};

const communityStageLabels: Record<string, string> = {
  intake: '任务受理',
  topic_research: '选题与知识研究',
  topic_gate: '选题自动确认',
  fact_check: '事实核查',
  fact_gate: '事实核查汇总',
  outline: '大纲生成',
  outline_gate: '大纲自动确认',
  draft: '初稿写作',
  draft_gate: '初稿自动确认',
  platform_adaptation: '平台适配',
  copy_review: '文案质检',
  media_production: '媒体素材生产',
  media_review: '媒体质检',
  prefill_gate: '交付前确认',
  manual_handoff: '准备人工交付',
  manual_publish_gate: '人工发布记录',
  self_review_gate: '发布后自评',
  data_review: '数据复盘',
  complete: '任务完成',
};

export const stageLabels = IS_COMMUNITY_BUILD ? communityStageLabels : standardStageLabels;

export function labelStage(stageId: string | undefined): string {
  if (!stageId) return '—';
  return stageLabels[stageId] || stageId;
}

export type Milestone = {
  id: string;
  label: string;
  stages: string[];
  /** 该里程碑内含必须人工决策的门禁 */
  isHardGate?: boolean;
  /** 该里程碑涉及平台安全填充 */
  isSecurityBound?: boolean;
};

const standardMilestones: Milestone[] = [
  { id: 'm1', label: '选题研究', stages: ['intake', 'topic_research', 'topic_gate'] },
  {
    id: 'm2',
    label: '事实核查与创作',
    stages: ['fact_check', 'fact_gate', 'outline', 'outline_gate', 'draft', 'draft_gate', 'platform_adaptation'],
  },
  { id: 'm3', label: '质检与素材', stages: ['copy_review', 'media_production', 'media_review'] },
  { id: 'm4', label: '交付确认', stages: ['prefill_gate', 'manual_handoff'], isHardGate: true },
  { id: 'm5', label: '平台安全填充', stages: ['safe_fill', 'fill_verify'], isSecurityBound: true },
  {
    id: 'm6',
    label: '发布与自评',
    stages: ['manual_publish_gate', 'self_review_gate', 'first_comment_gate', 'first_comment_fill', 'first_comment_publish_gate', 'data_review', 'complete'],
    isHardGate: true,
  },
];

const communityMilestones: Milestone[] = [
  { id: 'm1', label: '选题研究', stages: ['intake', 'topic_research', 'topic_gate'] },
  {
    id: 'm2',
    label: '事实核查与创作',
    stages: ['fact_check', 'fact_gate', 'outline', 'outline_gate', 'draft', 'draft_gate', 'platform_adaptation'],
  },
  { id: 'm3', label: '质检与素材', stages: ['copy_review', 'media_production', 'media_review'] },
  { id: 'm4', label: '人工交付', stages: ['prefill_gate', 'manual_handoff'], isHardGate: true },
  {
    id: 'm5',
    label: '发布与复盘',
    stages: ['manual_publish_gate', 'self_review_gate', 'data_review', 'complete'],
    isHardGate: true,
  },
];

export const milestones = IS_COMMUNITY_BUILD ? communityMilestones : standardMilestones;

const standardGateTitles: Record<string, { title: string; hint: string }> = {
  topic_gate: { title: '确认选题方向', hint: '选题确认后才会进入事实核查' },
  fact_gate: { title: '确认事实依据', hint: '企业资料、产品服务、数据与案例出处核验无误后放行' },
  outline_gate: { title: '确认大纲', hint: '大纲确认后进入初稿写作' },
  draft_gate: { title: '确认初稿', hint: '初稿确认后进入多平台改写' },
  prefill_gate: { title: '填充前确认', hint: '请核对各平台的文案和素材，确认后进入草稿填充' },
  manual_publish_gate: {
    title: '确认各平台已发布',
    hint: '系统不会自动发布；逐平台登记公开作品链接与可核实的发布时间',
  },
  self_review_gate: {
    title: '登记发布后自评',
    hint: '复制自评内容并由你本人决定是否发布；系统只保存逐平台人工选择',
  },
  first_comment_gate: {
    title: '确认自评/首评',
    hint: '系统会打开各平台已发布作品页面并自动填入首评；只填不发，发布动作由你手动完成',
  },
  first_comment_publish_gate: {
    title: '确认首评已手动发送',
    hint: '系统已把首评填进评论框（只填不发）；请逐平台检查并手动发送，然后点击确认',
  },
};

const communityGateTitles: Record<string, { title: string; hint: string }> = {
  topic_gate: { title: '确认选题方向', hint: '选题确认后才会进入事实核查' },
  fact_gate: { title: '确认事实依据', hint: '企业资料、产品服务、数据与案例出处核验无误后放行' },
  outline_gate: { title: '确认大纲', hint: '大纲确认后进入初稿写作' },
  draft_gate: { title: '确认初稿', hint: '初稿确认后进入多平台改写' },
  prefill_gate: { title: '确认交付包', hint: '请核对各平台文案与素材，确认后生成可复制的人工交付包' },
  manual_publish_gate: {
    title: '登记人工发布结果',
    hint: '逐平台登记公开作品链接与可核实的发布时间；系统不会登录或发布',
  },
  self_review_gate: {
    title: '登记发布后自评',
    hint: '复制自评内容并由你本人决定是否发布；系统只保存逐平台人工选择',
  },
};

export const gateTitles = IS_COMMUNITY_BUILD ? communityGateTitles : standardGateTitles;

export function labelGate(stageId: string | undefined, fallback: string): { title: string; hint: string } {
  if (stageId && gateTitles[stageId]) return gateTitles[stageId];
  return { title: fallback, hint: '' };
}

export const eventLabels: Record<string, string> = {
  task_created: '任务已创建',
  stage_started: '阶段开始',
  stage_completed: '阶段完成',
  stage_failed: '阶段失败',
  gate_opened: '等待人工确认',
  gate_decision: '人工已决策',
  artifact_produced: '产物已生成',
  supervision_pass: '系统验收通过',
  supervision_rework: '系统要求重试',
  run_requested: '开始推进',
  run_finished: '本轮推进结束',
  error: '发生错误',
};

export function labelEvent(eventType: string | undefined): string {
  if (!eventType) return '动态更新';
  return eventLabels[eventType] || eventType.replace(/_/g, ' ');
}

/** 退回重做的快捷原因，点击即填入证据框 */
export const reworkReasons = ['事实或数字有误', '风格与定位不符', '内容太空泛', '排版或封面问题'];
