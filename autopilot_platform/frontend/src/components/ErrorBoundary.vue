<script setup lang="ts">
import { computed, onErrorCaptured, onMounted, ref, watch } from "vue";
import { Button as AButton, Result as AResult } from "ant-design-vue";
import { useI18n } from "../composables/useI18n";

const { t } = useI18n();

const props = withDefaults(
  defineProps<{
    title?: string;
    resetKey?: string | number;
  }>(),
  {
    title: undefined,
    resetKey: undefined,
  },
);

const resolvedTitle = computed(() => props.title ?? t("errorBoundary.title"));

const capturedError = ref<Error | null>(null);
const capturedInfo = ref("");
const remountKey = ref(0);
const isMounted = ref(false);

onMounted(() => {
  isMounted.value = true;
});

const errorMessage = computed(() => {
  if (!capturedError.value) return "";
  return capturedError.value.message || String(capturedError.value) || t("errorBoundary.unknownError");
});

onErrorCaptured((err, _instance, info) => {
  const normalized = err instanceof Error ? err : new Error(String(err));
  console.error("[ErrorBoundary] Captured child error:", { info, error: err });
  if (isMounted.value) {
    capturedError.value = normalized;
    capturedInfo.value = info || "";
  } else {
    void Promise.resolve().then(() => {
      capturedError.value = normalized;
      capturedInfo.value = info || "";
    });
  }
  return false;
});

watch(
  () => props.resetKey,
  () => {
    if (capturedError.value) {
      capturedError.value = null;
      capturedInfo.value = "";
    }
  },
);

function handleRetry() {
  capturedError.value = null;
  capturedInfo.value = "";
  remountKey.value += 1;
}

function handleReload() {
  window.location.reload();
}
</script>

<template>
  <div class="ap-error-boundary-root">
    <div v-if="capturedError" key="error" class="ap-error-boundary" role="alert">
      <AResult status="error" :title="resolvedTitle" :sub-title="errorMessage">
        <template #extra>
          <AButton type="primary" data-testid="error-boundary-retry" @click="handleRetry">
            {{ t("errorBoundary.retry") }}
          </AButton>
          <AButton data-testid="error-boundary-reload" @click="handleReload">
            {{ t("errorBoundary.reload") }}
          </AButton>
        </template>
      </AResult>
    </div>
    <div v-else :key="`body-${remountKey}`" class="ap-error-boundary-body">
      <slot />
    </div>
  </div>
</template>

<style scoped>
.ap-error-boundary-root,
.ap-error-boundary-body {
  width: 100%;
  min-width: 0;
}

.ap-error-boundary {
  padding: 24px 16px;
  border-radius: 10px;
  background: var(--vben-bg-surface, #ffffff);
  border: 1px solid var(--vben-border, #e5e7eb);
}
</style>
