import {useState} from 'react';

export type Language = 'zh-CN' | 'en';
const key = 'memory-hub.language';
function readLanguage(): Language {
  try { return localStorage.getItem(key) === 'en' ? 'en' : 'zh-CN'; }
  catch { return 'zh-CN'; }
}
let locale = readLanguage();
document.documentElement.lang = locale;

export function useLanguage() {
  const [language, setLanguage] = useState(locale);
  function changeLanguage(value: Language) {
    locale = value;
    document.documentElement.lang = value;
    try { localStorage.setItem(key, value); } catch { /* Session-only preference. */ }
    setLanguage(value);
  }
  return {language, changeLanguage};
}

export {t} from './translate';
