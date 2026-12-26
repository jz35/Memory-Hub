export const CAPABILITY_KEYS = ['capture', 'recall', 'handoff', 'execute', 'review'] as const;
export type CapabilityKey = (typeof CAPABILITY_KEYS)[number];

export const CAPABILITY_LABELS: Record<CapabilityKey, {zh: string; en: string}> = {
  capture: {zh: '采集', en: 'Capture'},
  recall: {zh: '查询', en: 'Recall'},
  handoff: {zh: '交接', en: 'Handoff'},
  execute: {zh: '执行', en: 'Execute'},
  review: {zh: '审查', en: 'Review'},
};

export const CAPABILITY_REASON_LABELS: Record<string, {zh: string; en: string}> = {
  unsupported: {zh: '适配器不支持', en: 'Not supported'},
  project_paused: {zh: '项目已暂停', en: 'Project paused'},
  source_not_configured: {zh: '未配置来源', en: 'Source not configured'},
  source_paused: {zh: '来源已暂停', en: 'Source paused'},
  handoff_writes_disabled: {zh: '交接写入已关闭', en: 'Handoff writes off'},
  collaboration_disabled: {zh: '协作未启用', en: 'Collaboration disabled'},
  runner_not_authorized: {zh: '未授权执行器', en: 'Runner not authorized'},
  reviewer_not_configured: {zh: '未配置审查者', en: 'Reviewer not configured'},
  experimental: {zh: '实验阶段（待实测）', en: 'Experimental'},
  unavailable: {zh: '本机不可用', en: 'Unavailable'},
  unauthorized: {zh: '未授权', en: 'Not authorized'},
  revoked: {zh: '已撤销', en: 'Revoked'},
};

export function capabilityReasonText(reason: string, lang: 'zh' | 'en'): string {
  if (!reason) return lang === 'zh' ? '可用' : 'Enabled';
  return CAPABILITY_REASON_LABELS[reason]?.[lang] || reason;
}
