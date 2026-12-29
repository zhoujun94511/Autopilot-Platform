import { createApp } from "vue";
import { ConfigProvider } from "ant-design-vue";
import "ant-design-vue/dist/reset.css";
import App from "./App.vue";
import "./styles.css";
import "./styles/vben-theme.css";
import { applyStoredTheme } from "./composables/useTheme";
import { loadPlatformBootstrap } from "./api/bootstrap";
import { pinia } from "./stores";
import { router } from "./router";
import { installRouteGuards } from "./router/guards";
import { wirePlatformRuntime } from "./composables/platformRuntime";

const PRELOAD_RELOAD_KEY = "ap-mc-vite-preload-reload-ts";
const PRELOAD_RELOAD_WINDOW_MS = 30_000;

window.addEventListener("vite:preloadError", (event) => {
  event.preventDefault();
  try {
    const now = Date.now();
    const last = Number(sessionStorage.getItem(PRELOAD_RELOAD_KEY) || "0");
    if (Number.isFinite(last) && last > 0 && now - last < PRELOAD_RELOAD_WINDOW_MS) {
      console.error("[AutoPilot] Chunk preload error repeated within 30s; skipping reload.");
      return;
    }
    sessionStorage.setItem(PRELOAD_RELOAD_KEY, String(now));
  } catch {
    return;
  }
  window.location.reload();
});

applyStoredTheme();
void loadPlatformBootstrap().finally(() => {
  const app = createApp(App);
  app.config.errorHandler = (err, instance, info) => {
    const opts = instance?.$options as { name?: string; __name?: string } | undefined;
    const component = opts?.name || opts?.__name || "AnonymousComponent";
    console.error("[AutoPilot UI Error]", {
      component,
      info,
      error: err,
    });
  };
  app.use(pinia);
  app.use(router);
  app.use(ConfigProvider);
  wirePlatformRuntime(router);
  installRouteGuards(router);
  app.mount("#app");
});
