// Only translate application-owned labels, never project or transcript data.
export function t(zh: string, en: string) {
  return typeof document !== 'undefined' && document.documentElement.lang === 'en' ? en : zh;
}
