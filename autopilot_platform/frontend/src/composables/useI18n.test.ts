import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { zhCNMessages } from "../locales/zh-CN";
import { enUSMessages } from "../locales/en-US";
import {
  LOCALE_STORAGE_KEY,
  syncLocaleFromStorage,
  useI18n,
} from "./useI18n";

beforeEach(() => {
  localStorage.clear();
  syncLocaleFromStorage();
});

afterEach(() => {
  vi.restoreAllMocks();
  localStorage.clear();
  syncLocaleFromStorage();
});

describe("useI18n", () => {
  it("defaults to zh-CN with exact Chinese copy", () => {
    const { locale, t } = useI18n();
    expect(locale.value).toBe("zh-CN");
    expect(t("network.offlineBanner")).toBe("网络连接已断开，恢复后将自动重连");
    expect(t("network.reconnected")).toBe("网络已恢复连接");
    expect(t("errorBoundary.title")).toBe("页面渲染异常");
  });

  it("switches to en-US reactively and translates messages", () => {
    const { locale, setLocale, t } = useI18n();
    setLocale("en-US");
    expect(locale.value).toBe("en-US");
    expect(t("network.reconnected")).toBe("Network connection restored");
    expect(t("nav.dashboard")).toBe("Dashboard");
  });

  it("interpolates {param} placeholders and leaves unknown placeholders intact", () => {
    const { setLocale, t } = useI18n();
    expect(t("status.itemCount", { count: 12 })).toBe("共 12 项");
    expect(t("status.greeting", { name: "Alice" })).toBe("你好，Alice");

    setLocale("en-US");
    expect(t("status.itemCount", { count: 7 })).toBe("7 items");
    expect(t("status.greeting", { name: "Bob" })).toBe("Hello, Bob");
    expect(t("status.greeting", {})).toBe("Hello, {name}");
  });

  it("falls back to key when missing in both catalogs", () => {
    const { setLocale, t } = useI18n();
    setLocale("en-US");
    expect(t("nonexistent.message.key")).toBe("nonexistent.message.key");
  });

  it("persists locale to localStorage under ap_locale and restores it", () => {
    const { locale, setLocale } = useI18n();
    setLocale("en-US");
    expect(localStorage.getItem(LOCALE_STORAGE_KEY)).toBe("en-US");

    // Simulate reload: reset ref via syncLocaleFromStorage
    locale.value = "zh-CN";
    expect(syncLocaleFromStorage()).toBe("en-US");
    expect(locale.value).toBe("en-US");
  });

  it("handles localStorage errors gracefully without throwing", () => {
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("QuotaExceededError");
    });
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new Error("SecurityError");
    });

    const { locale, setLocale } = useI18n();
    expect(() => setLocale("en-US")).not.toThrow();
    expect(locale.value).toBe("en-US");
    expect(syncLocaleFromStorage()).toBe("zh-CN");
  });

  it("maintains 1:1 key parity between zh-CN and en-US catalogs with non-empty values", () => {
    const zhKeys = Object.keys(zhCNMessages).sort();
    const enKeys = Object.keys(enUSMessages).sort();
    expect(zhKeys).toEqual(enKeys);

    for (const key of zhKeys) {
      expect(zhCNMessages[key as keyof typeof zhCNMessages].trim().length).toBeGreaterThan(0);
      expect(enUSMessages[key as keyof typeof enUSMessages].trim().length).toBeGreaterThan(0);
    }
  });
});
