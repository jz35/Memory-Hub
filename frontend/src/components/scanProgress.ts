import {t} from '../i18n';

export function scanProgress(counts: Record<string, number>) {
  const skipped = counts.baseline || 0;
  const pending = counts.pending || 0;
  const total = Object.values(counts).reduce((sum, count) => sum + count, 0) - skipped;
  return t(`已检查 ${total - pending}/${total} 个文件 · 待处理 ${pending} · 未补录历史 ${skipped}`,
    `Checked ${total - pending}/${total} files · Pending ${pending} · History skipped ${skipped}`);
}
