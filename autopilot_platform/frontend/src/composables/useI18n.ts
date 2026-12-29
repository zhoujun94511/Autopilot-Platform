/**
 * Lightweight reactive i18n composable with zh-CN default, en-US support,
 * `{param}` interpolation, zh-CN fallback, and safe localStorage persistence.
 */
import { ref, type Ref } from "vue";
import { zhCNMessages, type MessageKey } from "../locales/zh-CN";
import { enUSMessages } from "../locales/en-US";

export type Locale = "zh-CN" | "en-US";
export type I18nParams = Record<string, string | number>;

export const LOCALE_STORAGE_KEY = "ap_locale";

const catalogs: Record<Locale, Record<string, string>> = {
  "zh-CN": zhCNMessages,
  "en-US": enUSMessages,
};

function readStoredLocale(): Locale {
  try {
    if (typeof localStorage === "undefined") return "zh-CN";
    const raw = localStorage.getItem(LOCALE_STORAGE_KEY);
    if (raw === "en-US" || raw === "zh-CN") {
      return raw;
    }
  } catch {
    /* ignore storage errors in restricted environments */
  }
  return "zh-CN";
}

function writeStoredLocale(loc: Locale): void {
  try {
    if (typeof localStorage === "undefined") return;
    localStorage.setItem(LOCALE_STORAGE_KEY, loc);
  } catch {
    /* ignore storage errors in restricted environments */
  }
}

const locale: Ref<Locale> = ref<Locale>(readStoredLocale());

export function syncLocaleFromStorage(): Locale {
  const stored = readStoredLocale();
  locale.value = stored;
  return stored;
}

export function setLocale(loc: Locale): void {
  const normalized: Locale = loc === "en-US" ? "en-US" : "zh-CN";
  locale.value = normalized;
  writeStoredLocale(normalized);
}

function interpolate(template: string, params?: I18nParams): string {
  if (!params) return template;
  return template.replace(/\{([A-Za-z0-9_]+)\}/g, (match, name: string) => {
    if (Object.prototype.hasOwnProperty.call(params, name)) {
      return String(params[name]);
    }
    return match;
  });
}

export function t(key: MessageKey | (string & {}), params?: I18nParams): string {
  const activeCatalog = catalogs[locale.value];
  const fallbackCatalog = catalogs["zh-CN"];
  const raw = activeCatalog[key] ?? fallbackCatalog[key] ?? key;
  return interpolate(raw, params);
}

export function useI18n() {
  return {
    locale,
    setLocale,
    t,
  };
}
