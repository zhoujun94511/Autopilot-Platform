<script setup lang="ts">
defineOptions({ name: "AesWhitelistPanel" });

import { computed, onActivated, onMounted, ref } from "vue";
import {
  ApiHttpError,
  apiErrorMessage,
  getAesWhitelist,
  updateAesWhitelist,
  type AesWhitelistConfig,
} from "../api";

const loading = ref(false);
const saving = ref(false);
const forbidden = ref(false);
const error = ref("");
const notice = ref("");
let loadSeq = 0;

const serverConfig = ref<AesWhitelistConfig | null>(null);
const enabled = ref(false);
const enforceRequired = ref(false);
const encryptedPathsText = ref("");
const whitelistPathsText = ref("");

const immutablePaths = computed(() => serverConfig.value?.immutable_whitelist_paths ?? []);
const mandatoryEncryptedPaths = computed(() => serverConfig.value?.mandatory_encrypted_paths ?? []);

function parsePaths(text: string): string[] {
  return [...new Set(text.split(/\r?\n/).map((s) => s.trim()).filter(Boolean))];
}

const isDirty = computed(() => {
  const cfg = serverConfig.value;
  if (!cfg) return false;
  return (
    enabled.value !== Boolean(cfg.enabled) ||
    enforceRequired.value !== Boolean(cfg.enforce_required) ||
    parsePaths(encryptedPathsText.value).join("\n") !== (cfg.encrypted_paths || []).join("\n") ||
    parsePaths(whitelistPathsText.value).join("\n") !== (cfg.whitelist_paths || []).join("\n")
  );
});

function applyConfig(cfg: AesWhitelistConfig) {
  serverConfig.value = {
    enabled: Boolean(cfg.enabled),
    algorithm: cfg.algorithm || "AES-256-GCM",
    version: cfg.version || "v1",
    enforce_required: Boolean(cfg.enforce_required),
    whitelist_paths: [...(cfg.whitelist_paths || [])],
    encrypted_paths: [...(cfg.encrypted_paths || [])],
    immutable_whitelist_paths: [...(cfg.immutable_whitelist_paths || [])],
    mandatory_encrypted_paths: [...(cfg.mandatory_encrypted_paths || [])],
  };
  enabled.value = serverConfig.value.enabled;
  enforceRequired.value = serverConfig.value.enforce_required;
  encryptedPathsText.value = serverConfig.value.encrypted_paths.join("\n");
  whitelistPathsText.value = serverConfig.value.whitelist_paths.join("\n");
}

async function loadConfig() {
  if (saving.value) return;
  const seq = ++loadSeq;
  loading.value = true;
  forbidden.value = false;
  error.value = "";
  notice.value = "";
  try {
    const cfg = await getAesWhitelist();
    if (seq === loadSeq) applyConfig(cfg);
  } catch (e) {
    if (seq !== loadSeq) return;
    if (e instanceof ApiHttpError && e.status === 403) forbidden.value = true;
    else error.value = apiErrorMessage(e);
  } finally {
    if (seq === loadSeq) loading.value = false;
  }
}

async function onSave() {
  if (saving.value || !serverConfig.value) return;
  const encrypted_paths = parsePaths(encryptedPathsText.value);
  const whitelist_paths = parsePaths(whitelistPathsText.value);
  const badPath = [...encrypted_paths, ...whitelist_paths].find((p) => !p.startsWith("/") || /\s/.test(p));
  if (badPath) {
    error.value = `路径格式无效（须以 / 开头且不含空白字符）：${badPath}`;
    return;
  }
  saving.value = true;
  error.value = "";
  notice.value = "";
  loadSeq += 1;
  try {
    const updated = await updateAesWhitelist({
      enabled: enabled.value,
      enforce_required: enforceRequired.value,
      encrypted_paths,
      whitelist_paths,
    });
    applyConfig(updated);
    notice.value = "AES 传输加密策略已保存并生效";
  } catch (e) {
    error.value = apiErrorMessage(e);
  } finally {
    saving.value = false;
  }
}

onMounted(() => { void loadConfig(); });
onActivated(() => { void loadConfig(); });
</script>

<template>
  <section v-if="!forbidden" class="aes-panel" aria-labelledby="aes-whitelist-title">
    <header class="aes-head">
      <div>
        <div class="aes-title-row">
          <h3 id="aes-whitelist-title" class="aes-title">AES-256-GCM 传输加密白名单</h3>
          <span v-if="serverConfig" class="aes-badge" :class="{ on: serverConfig.enabled }">
            {{ serverConfig.enabled ? "已启用" : "未启用" }} · {{ serverConfig.algorithm }} {{ serverConfig.version }}
          </span>
        </div>
        <p class="aes-sub">按接口精确路径或通配符配置（如 <code>/api/v1/webhooks/*</code>）传输层加密范围与明文白名单，保存后立即生效。</p>
      </div>
      <button type="button" class="small" :disabled="loading || saving" @click="loadConfig">
        {{ loading ? "加载中…" : "刷新" }}
      </button>
    </header>

    <div v-if="error" class="msg bad" role="alert">{{ error }}</div>
    <div v-if="notice" class="msg ok" role="status">{{ notice }}</div>
    <p v-if="loading && !serverConfig" class="aes-sub" role="status">正在加载传输加密策略…</p>

    <div v-else-if="serverConfig" class="aes-body">
      <div class="aes-switches">
        <label class="aes-switch">
          <input v-model="enabled" type="checkbox" :disabled="saving" />
          <span>启用 AES-256-GCM 传输加密 (<code>enabled</code>)</span>
        </label>
        <label class="aes-switch">
          <input v-model="enforceRequired" type="checkbox" :disabled="saving" />
          <span>强制加密校验 (<code>enforce_required</code>)</span>
        </label>
      </div>

      <div class="aes-grid">
        <label class="aes-field">
          <span class="aes-label">加密路径清单 (<code>encrypted_paths</code>)</span>
          <textarea v-model="encryptedPathsText" rows="5" class="aes-textarea mono" placeholder="/api/v1/..." :disabled="saving" />
          <span class="aes-hint">每行一条路径（支持 <code>*</code> 通配符），命中时要求加密传输。</span>
        </label>
        <label class="aes-field">
          <span class="aes-label">明文白名单路径 (<code>whitelist_paths</code>)</span>
          <textarea v-model="whitelistPathsText" rows="5" class="aes-textarea mono" placeholder="/health" :disabled="saving" />
          <span class="aes-hint">每行一条路径（支持 <code>*</code> 通配符），放行明文请求。</span>
        </label>
      </div>

      <div v-if="immutablePaths.length" class="aes-readonly">
        <span class="aes-label">不可变白名单 (<code>immutable_whitelist_paths</code>)</span>
        <div class="aes-badges">
          <code v-for="p in immutablePaths" :key="p" class="aes-pill">{{ p }}</code>
        </div>
      </div>

      <div v-if="mandatoryEncryptedPaths.length" class="aes-readonly">
        <span class="aes-label">强制加密认证接口 (<code>mandatory_encrypted_paths</code>)</span>
        <div class="aes-badges">
          <code v-for="p in mandatoryEncryptedPaths" :key="p" class="aes-pill aes-pill--accent">{{ p }}</code>
        </div>
      </div>

      <footer class="aes-foot">
        <button type="button" class="primary" :disabled="saving || loading || !isDirty" @click="onSave">
          {{ saving ? "保存中…" : "保存策略" }}
        </button>
      </footer>
    </div>
  </section>
</template>

<style scoped>
.aes-panel { margin-top: 1.25rem; padding-top: 1rem; border-top: 1px solid var(--line); display: flex; flex-direction: column; gap: 0.75rem; }
.aes-head { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: flex-start; gap: 0.75rem; }
.aes-title-row { display: flex; flex-wrap: wrap; align-items: center; gap: 0.5rem; }
.aes-title { margin: 0; font-size: 1rem; }
.aes-sub, .aes-hint { margin: 0.2rem 0 0; color: var(--muted); font-size: var(--font-size-meta); }
.aes-badge { font-size: var(--font-size-meta); padding: 0.1rem 0.45rem; border-radius: var(--radius-sm); border: 1px solid var(--line); color: var(--muted); }
.aes-badge.on, .aes-pill--accent { border-color: var(--accent); color: var(--accent-text, var(--accent)); }
.aes-body { display: flex; flex-direction: column; gap: 0.85rem; }
.aes-switches { display: flex; flex-wrap: wrap; gap: 0.75rem 1.5rem; }
.aes-switch { display: inline-flex; align-items: center; gap: 0.45rem; font-size: var(--font-size-body); cursor: pointer; }
.aes-switch input { width: auto; margin: 0; }
.aes-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(18rem, 100%), 1fr)); gap: 0.85rem 1rem; }
.aes-field, .aes-readonly { display: flex; flex-direction: column; gap: 0.35rem; }
.aes-label { font-size: var(--font-size-meta); font-weight: 600; }
.aes-textarea { width: 100%; resize: vertical; font-size: var(--font-size-meta); }
.aes-badges { display: flex; flex-wrap: wrap; gap: 0.4rem; }
.aes-pill { padding: 0.15rem 0.45rem; border-radius: var(--radius-sm); border: 1px solid var(--line-soft); font-size: var(--font-size-meta); color: var(--muted); }
.aes-foot { display: flex; justify-content: flex-end; }
.msg.bad, .msg.ok { margin: 0; }
</style>
