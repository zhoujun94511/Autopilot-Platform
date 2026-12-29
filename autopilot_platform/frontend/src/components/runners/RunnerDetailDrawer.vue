<script setup lang="ts">
import { computed, ref, watch } from "vue";
import type { Device, Runner } from "../../api";
import {
  displayName,
  platformBadgeLabel,
  runnerDetailHeartbeatLabel,
  runnerOnlineBadgeClass,
  runnerOnlineBadgeLabel,
  runnerSourceLabel,
} from "../../utils/deviceDisplay";
import {
  clampPage,
  NESTED_DEVICE_PAGE_SIZE,
  slicePage,
} from "../../composables/useRunnersHelpers";
import ApModal from "../ApModal.vue";
import DataPager from "../common/DataPager.vue";

const props = defineProps<{
  runner: Runner | null;
  devices: Device[];
  isManaged: boolean;
  managedRunning: boolean;
  orgLabel: string;
}>();

const emit = defineEmits<{
  (e: "close"): void;
}>();

const detailDevicePage = ref(1);
const detailDevicePageSize = ref(NESTED_DEVICE_PAGE_SIZE);

const presenceContext = computed(() => ({
  isManagedRow: props.isManaged,
  managedRunning: props.managedRunning,
}));

const pagedDetailDevices = computed(() =>
  slicePage(props.devices, detailDevicePage.value, detailDevicePageSize.value),
);

function setDetailDevicePage(next: number) {
  detailDevicePage.value = clampPage(
    props.devices.length,
    next,
    detailDevicePageSize.value,
  );
}

function setDetailDevicePageSize(next: number) {
  detailDevicePageSize.value = Math.max(1, next);
  detailDevicePage.value = 1;
}

watch(
  () => props.runner?.runner_id,
  () => {
    detailDevicePage.value = 1;
  },
);

watch(
  () => props.devices,
  (rows) => {
    detailDevicePage.value = clampPage(
      rows.length,
      detailDevicePage.value,
      detailDevicePageSize.value,
    );
  },
);
</script>

<template>
  <ApModal
    v-if="runner"
    :title="`执行节点 · ${runner.runner_id}`"
    variant="drawer"
    @close="emit('close')"
  >
    <div class="runner-detail-status">
      <span
        class="status-badge"
        :class="runnerOnlineBadgeClass(runner, presenceContext)"
      >
        {{ runnerOnlineBadgeLabel(runner, presenceContext) }}
      </span>
      <span
        class="pill source-pill"
        :class="{ ok: isManaged && managedRunning }"
      >{{ runnerSourceLabel(runner.registration_source) }}</span>
    </div>
    <dl class="detail-grid">
      <dt>主机名</dt>
      <dd>{{ runner.hostname || "-" }}</dd>
      <dt>来源</dt>
      <dd>{{ runnerSourceLabel(runner.registration_source) }}</dd>
      <template v-if="runner.registration_source === 'ide'">
        <dt>使用范围</dt>
        <dd>仅所有者与平台管理员，不进入公共设备池</dd>
      </template>
      <dt>归属组织</dt>
      <dd>{{ orgLabel || "未绑定" }}</dd>
      <dt>版本</dt>
      <dd class="mono">{{ runner.version || "-" }}</dd>
      <dt>最近心跳</dt>
      <dd>{{ runnerDetailHeartbeatLabel(runner, presenceContext) }}</dd>
      <dt>专属令牌</dt>
      <dd>{{ runner.has_token ? "已授权" : "未签发" }}</dd>
      <dt>能力</dt>
      <dd>
        <span v-for="cap in runner.capabilities" :key="cap" class="cap-tag">{{ cap }}</span>
        <span v-if="!runner.capabilities || !runner.capabilities.length">-</span>
      </dd>
    </dl>
    <p v-if="!isManaged" class="detail-empty remote-note">
      平台共享节点：网页不能替你启动。请在插手机的那台电脑上执行启动命令，机房建议做成开机自启。
    </p>

    <h4 class="detail-subtitle">挂载设备（{{ devices.length }}）</h4>
    <p v-if="!devices.length" class="detail-empty">
      {{
        runner.online
          ? "该节点当前无在线设备。"
          : isManaged && !managedRunning
            ? "本机托管未运行；启动后设备会自动上报。"
            : "节点未连接，无法获取其实时设备信息。"
      }}
    </p>
    <div v-else class="detail-device-list">
      <div v-for="d in pagedDetailDevices" :key="d.udid" class="detail-device-row">
        <div class="ddr-main">
          <span class="platform-mini-badge" :class="d.platform.toLowerCase()">
            {{ platformBadgeLabel(d.platform) }}
          </span>
          <span class="ddr-name">{{ displayName(d) }}</span>
          <span v-if="d.busy" class="st busy">占用中</span>
          <span v-else-if="d.admin_disabled" class="st maint">维护中</span>
          <span v-else class="st free">空闲</span>
        </div>
        <div class="ddr-meta mono">
          <span :title="d.udid">{{ d.udid }}</span>
          <span v-if="d.os_version">· {{ d.os_version }}</span>
          <span v-if="d.backends?.length">· {{ d.backends.join(", ") }}</span>
        </div>
      </div>
      <DataPager
        v-if="devices.length > NESTED_DEVICE_PAGE_SIZE || detailDevicePage > 1"
        :total="devices.length"
        :page="detailDevicePage"
        :page-size="detailDevicePageSize"
        @update:page="setDetailDevicePage"
        @update:page-size="setDetailDevicePageSize"
      />
    </div>
    <template #actions>
      <button type="button" class="ghost" @click="emit('close')">关闭详情</button>
    </template>
  </ApModal>
</template>

<style scoped>
.source-pill {
  margin-left: 0.35rem;
  font-size: 0.68rem;
}

.remote-note {
  margin: 0 0 1rem;
}

.cap-tag {
  font-size: 0.72rem;
  background-color: var(--control-bg);
  border: 1px solid var(--line);
  padding: 0.1rem 0.4rem;
  border-radius: 4px;
  color: var(--muted);
}

.runner-detail-status {
  display: flex;
  align-items: center;
  gap: 0.6rem;
  flex-wrap: wrap;
  margin-bottom: 1rem;
}

.detail-grid {
  display: grid;
  grid-template-columns: 5rem 1fr;
  gap: 0.5rem 1rem;
  margin: 0 0 1.25rem;
}

.detail-grid dt {
  color: var(--muted);
  font-size: 0.8rem;
  font-weight: 600;
}

.detail-grid dd {
  margin: 0;
  font-size: 0.82rem;
  display: flex;
  flex-wrap: wrap;
  gap: 0.35rem;
}

.detail-subtitle {
  margin: 0 0 0.6rem;
  font-size: 0.85rem;
  font-weight: 700;
  border-bottom: 1px solid var(--line);
  padding-bottom: 0.35rem;
}

.detail-empty {
  color: var(--muted);
  font-size: 0.82rem;
}

.detail-device-list {
  display: flex;
  flex-direction: column;
  gap: 0.5rem;
}

.detail-device-row {
  border: 1px solid var(--line);
  border-radius: var(--radius-md);
  padding: 0.5rem 0.6rem;
  background: var(--surface-soft, var(--control-bg));
}

.ddr-main {
  display: flex;
  align-items: center;
  gap: 0.5rem;
}

.ddr-name {
  font-weight: 600;
  flex: 1;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.ddr-meta {
  margin-top: 0.3rem;
  font-size: 0.72rem;
  color: var(--muted);
  display: flex;
  flex-wrap: wrap;
  gap: 0.3rem;
}

.platform-mini-badge {
  display: inline-block;
  min-width: 2.2em;
  text-align: center;
  font-size: 0.65rem;
  font-weight: 800;
  padding: 0.1rem 0.35rem;
  border-radius: 3px;
  border: 1px solid var(--line);
}
.platform-mini-badge.android { color: var(--ok-soft-fg, #2e7d32); }
.platform-mini-badge.ios { color: var(--purple-soft-fg, #6a1b9a); }
.platform-mini-badge.web { color: var(--info-soft-fg, #1565c0); }
.platform-mini-badge.http { color: var(--accent-text, #6a1b9a); }

.st {
  font-size: 0.7rem;
  font-weight: 700;
  padding: 0.05rem 0.4rem;
  border-radius: var(--radius-sm);
}
.st.busy { color: var(--bad); background: var(--danger-soft-bg); }
.st.maint { color: var(--warning-soft-fg); background: var(--warning-soft-bg); }
.st.free { color: var(--ok-soft-fg); background: var(--ok-soft-bg); }
</style>
