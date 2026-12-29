<script setup lang="ts">
import { computed, ref, watch } from "vue";
import { storeToRefs } from "pinia";
import { useShellStore } from "../../stores/shellStore";
import { useExecStore } from "../../stores/execution";
import { notify } from "../../composables/useNotify";
import {
  clampPage,
  formatRunnerTime,
  inventoryHaystack,
  NESTED_DEVICE_PAGE_SIZE,
  occupancyKindLabel,
  slicePage,
} from "../../composables/useRunnersHelpers";
import { displayName, platformBadgeLabel } from "../../utils/deviceDisplay";
import {
  filterInventoryByStatus,
  isInventoryDeviceRegistered,
  partitionCheckedUdids,
  type InventoryStatusFilter,
} from "../../utils/inventoryRegister";
import {
  api,
  apiErrorMessage,
  type ManagedRunnerStatus,
  type RunnerDeviceInventory,
  type RunnerDeviceSelectionResult,
  type RunnerInventoryDevice,
} from "../../api";
import ApModal from "../ApModal.vue";
import ApSelect from "../common/ApSelect.vue";
import DataPager from "../common/DataPager.vue";

const props = defineProps<{
  open: boolean;
  inventory: RunnerDeviceInventory | null;
  boundOrgId: string;
  defaultOrgId: string;
  orgOptions: Array<{ value: string; label: string }>;
  canOps: boolean;
  willStartManaged: boolean;
  orgLabelFn: (orgId: string) => string;
}>();

const emit = defineEmits<{
  (e: "close"): void;
  (e: "update:inventory", next: RunnerDeviceInventory): void;
}>();

const shell = useShellStore();
const exec = useExecStore();
const { managedRunner } = storeToRefs(exec);

const registerOrgId = ref("");
const saving = ref(false);
const checkedUdids = ref<string[]>([]);
const actionResult = ref("");
const inventoryPage = ref(1);
const inventoryPageSize = ref(NESTED_DEVICE_PAGE_SIZE);
const inventoryQuery = ref("");
const inventoryStatusFilter = ref<InventoryStatusFilter>("pending");

watch(
  () => [props.open, props.inventory?.runner_id] as const,
  ([isOpen, runnerId], prev) => {
    const [wasOpen, prevRunnerId] = prev ?? [false, undefined];
    if (isOpen && (!wasOpen || runnerId !== prevRunnerId)) {
      checkedUdids.value = [];
      inventoryQuery.value = "";
      inventoryStatusFilter.value = "pending";
      inventoryPage.value = 1;
      actionResult.value = "";
      registerOrgId.value = props.defaultOrgId;
    }
  },
  { immediate: true },
);

function deviceIsRegistered(d: RunnerInventoryDevice) {
  return isInventoryDeviceRegistered(props.inventory, d);
}

const searchedInventory = computed(() => {
  const all = props.inventory?.devices || [];
  const q = inventoryQuery.value.trim().toLowerCase();
  if (!q) return all;
  return all.filter((d) => inventoryHaystack(d).includes(q));
});

const filteredInventory = computed(() =>
  filterInventoryByStatus(
    searchedInventory.value,
    props.inventory,
    inventoryStatusFilter.value,
  ),
);

const pagedInventory = computed(() =>
  slicePage(filteredInventory.value, inventoryPage.value, inventoryPageSize.value),
);

const inventorySelectable = computed(() =>
  filteredInventory.value.filter((d) => !d.rejection_reason),
);

const pendingInventoryCount = computed(
  () =>
    filterInventoryByStatus(searchedInventory.value, props.inventory, "pending").length,
);

const registeredInventoryCount = computed(
  () =>
    filterInventoryByStatus(searchedInventory.value, props.inventory, "registered")
      .length,
);

const checkedPartition = computed(() =>
  partitionCheckedUdids(props.inventory, checkedUdids.value),
);
const checkedPendingUdids = computed(() => checkedPartition.value.pending);
const checkedRegisteredUdids = computed(() => checkedPartition.value.registered);

const allInventoryChecked = computed(() => {
  const candidates = inventorySelectable.value;
  return candidates.length > 0 && candidates.every((d) => checkedUdids.value.includes(d.udid));
});

const inventorySelectAllLabel = computed(() => {
  if (allInventoryChecked.value) return "取消全选";
  if (inventoryStatusFilter.value === "registered") return "全选已注册";
  if (inventoryStatusFilter.value === "pending") return "全选待注册";
  return "全选可用设备";
});

const needsOrgOnRegister = computed(
  () => !props.canOps && !props.boundOrgId && props.orgOptions.length > 0,
);

function resolvedRegisterOrgId(): string {
  return props.boundOrgId || registerOrgId.value.trim();
}

function setInventoryPage(next: number) {
  inventoryPage.value = clampPage(
    filteredInventory.value.length,
    next,
    inventoryPageSize.value,
  );
}

function setInventoryPageSize(next: number) {
  inventoryPageSize.value = Math.max(1, next);
  inventoryPage.value = 1;
}

watch(inventoryQuery, () => {
  inventoryPage.value = 1;
});
watch(inventoryStatusFilter, () => {
  inventoryPage.value = 1;
  checkedUdids.value = [];
});
watch(filteredInventory, (rows) => {
  inventoryPage.value = clampPage(rows.length, inventoryPage.value, inventoryPageSize.value);
});

function toggleInventoryDevice(udid: string, checked: boolean) {
  const next = new Set(checkedUdids.value);
  if (checked) next.add(udid);
  else next.delete(udid);
  checkedUdids.value = [...next];
}

function toggleAllInventory() {
  const pool = inventorySelectable.value;
  if (allInventoryChecked.value) {
    const drop = new Set(pool.map((d) => d.udid));
    checkedUdids.value = checkedUdids.value.filter((udid) => !drop.has(udid));
    return;
  }
  const next = new Set(checkedUdids.value);
  for (const d of pool) next.add(d.udid);
  checkedUdids.value = [...next];
}

async function applyDeviceSelection(action: "register" | "unregister") {
  const inventory = props.inventory;
  if (!inventory || !checkedUdids.value.length) {
    actionResult.value =
      inventoryStatusFilter.value === "registered"
        ? "请勾选要取消注册的设备"
        : "请勾选待注册设备";
    return;
  }
  const selected = checkedUdids.value;
  const split = partitionCheckedUdids(inventory, selected);
  const udids = action === "register" ? split.pending : split.registered;
  if (!udids.length) {
    actionResult.value =
      action === "register" ? "所选设备已注册，无需重复登记" : "所选设备尚未注册";
    return;
  }
  const orgId = resolvedRegisterOrgId();
  if (action === "register" && needsOrgOnRegister.value && !orgId) {
    actionResult.value = "请选择本机节点的归属组织";
    return;
  }
  saving.value = true;
  try {
    if (action === "register" && props.canOps && !props.boundOrgId && orgId) {
      await api(`/api/v1/runners/${encodeURIComponent(inventory.runner_id)}/scope`, {
        method: "PATCH",
        body: JSON.stringify({ org_id: orgId }),
      });
    }
    const out = await api<RunnerDeviceSelectionResult>(
      `/api/v1/runners/${encodeURIComponent(inventory.runner_id)}/device-selection`,
      {
        method: "PATCH",
        body: JSON.stringify({ action, udids }),
      },
    );
    const rejected = Object.entries(out.rejected || {});
    actionResult.value = [
      action === "register"
        ? `已注册 ${out.registered.length} 台`
        : `已取消 ${out.unregistered.length} 台`,
      rejected.length ? `拒绝 ${rejected.length} 台：${rejected.map(([u, r]) => `${u}（${r}）`).join("；")}` : "",
    ]
      .filter(Boolean)
      .join("。");
    if (action === "register" && props.willStartManaged) {
      const started = await api<ManagedRunnerStatus>("/api/v1/runners/managed/start", {
        method: "POST",
        body: orgId ? JSON.stringify({ org_id: orgId }) : undefined,
      });
      managedRunner.value = started;
    }
    const refreshed = await api<RunnerDeviceInventory>(
      `/api/v1/runners/${encodeURIComponent(inventory.runner_id)}/device-inventory`,
    );
    emit("update:inventory", refreshed);
    checkedUdids.value = [];
    await shell.refreshScopes(["runners", "devices", "managed-runner"]);
    const registeredOk =
      action === "register" && out.registered.length > 0 && rejected.length === 0;
    if (registeredOk) {
      const hints = [
        actionResult.value,
        props.willStartManaged
          ? "已尝试启动本机托管，节点上线后即可调度"
          : props.canOps
            ? "若在线设备仍看不到，请确认节点在线且心跳正常"
            : "若在线设备仍看不到，请确认节点在线且已绑定组织",
      ];
      notify(hints.filter(Boolean).join("。"), "success");
      actionResult.value = "";
      emit("close");
    }
  } catch (e) {
    actionResult.value = apiErrorMessage(e);
  } finally {
    saving.value = false;
  }
}
</script>

<template>
  <ApModal
    v-if="open"
    title="管理测试设备"
    description="默认只列出待注册设备。已注册的置灰保留在「已注册」里，不会再次提交；取消注册后后续心跳不会自动加回。"
    wide
    :close-on-backdrop="!saving"
    :close-on-esc="!saving"
    @close="emit('close')"
  >
    <div class="device-manager-toolbar">
      <button type="button" class="small" @click="toggleAllInventory">
        {{ inventorySelectAllLabel }}
      </button>
      <label class="toolbar-search inventory-search">
        <input
          v-model="inventoryQuery"
          type="search"
          placeholder="搜索编号 / 型号…"
          aria-label="搜索设备"
        />
      </label>
      <span class="muted">
        已选 {{ checkedUdids.length }} / {{ inventorySelectable.length }}
        <template v-if="checkedPendingUdids.length || checkedRegisteredUdids.length">
          （待注册 {{ checkedPendingUdids.length }} · 已注册 {{ checkedRegisteredUdids.length }}）
        </template>
        <template v-if="inventoryQuery.trim()">
          · 筛选 {{ filteredInventory.length }} / {{ inventory?.devices.length || 0 }}
        </template>
      </span>
    </div>
    <div
      v-if="inventory?.devices.length"
      class="filter-chips inventory-status-chips"
      role="tablist"
      aria-label="设备注册状态筛选"
    >
      <button
        type="button"
        role="tab"
        class="filter-chip"
        :class="{ active: inventoryStatusFilter === 'pending' }"
        :aria-selected="inventoryStatusFilter === 'pending'"
        @click="inventoryStatusFilter = 'pending'"
      >
        待注册
        <span class="chip-count">{{ pendingInventoryCount }}</span>
      </button>
      <button
        type="button"
        role="tab"
        class="filter-chip"
        :class="{ active: inventoryStatusFilter === 'registered' }"
        :aria-selected="inventoryStatusFilter === 'registered'"
        @click="inventoryStatusFilter = 'registered'"
      >
        已注册
        <span class="chip-count">{{ registeredInventoryCount }}</span>
      </button>
      <button
        type="button"
        role="tab"
        class="filter-chip"
        :class="{ active: inventoryStatusFilter === 'all' }"
        :aria-selected="inventoryStatusFilter === 'all'"
        @click="inventoryStatusFilter = 'all'"
      >
        全部
      </button>
    </div>
    <div class="device-org-box">
      <p v-if="boundOrgId" class="hint">
        将注册到组织 <strong>{{ orgLabelFn(boundOrgId) }}</strong>。设备进组织池，不绑某个项目。
      </p>
      <label v-else-if="needsOrgOnRegister" class="provision-field">
        <span>归属组织</span>
        <ApSelect
          v-model="registerOrgId"
          :options="orgOptions"
          placeholder="选择本机节点归属组织"
          aria-label="本机节点归属组织"
        />
        <small class="hint">本机节点尚未绑定组织。选定后随注册写入；设备不绑某个项目。</small>
      </label>
      <p v-else class="hint">该节点尚未绑定组织。注册后设备跟随节点，不绑某个项目。</p>
    </div>
    <template v-if="inventory?.devices.length">
      <div v-if="filteredInventory.length" class="inventory-list">
        <div
          v-for="d in pagedInventory"
          :key="d.udid"
          class="inventory-row"
          :class="{
            unavailable: Boolean(d.rejection_reason),
            'inventory-row-registered': deviceIsRegistered(d),
          }"
        >
          <label class="inventory-row-head">
            <input
              type="checkbox"
              :checked="checkedUdids.includes(d.udid)"
              :disabled="Boolean(d.rejection_reason)"
              @change="toggleInventoryDevice(d.udid, ($event.target as HTMLInputElement).checked)"
            />
            <span class="platform-mini-badge" :class="d.platform.toLowerCase()">{{ platformBadgeLabel(d.platform) }}</span>
            <span class="inventory-main">
              <strong>{{ displayName(d) }}</strong>
              <small class="mono">{{ d.udid }}</small>
            </span>
            <span class="pill" :class="{ ok: deviceIsRegistered(d) }">
              {{ deviceIsRegistered(d) ? "已注册" : "未注册" }}
            </span>
          </label>
          <aside v-if="d.occupancy_kind" class="occupancy-card">
            <div class="occupancy-card-head">
              <span class="occupancy-kind">{{ occupancyKindLabel(d.occupancy_kind) }}</span>
              <strong>{{ d.occupancy_reason || "未填写名称或用途" }}</strong>
            </div>
            <dl class="occupancy-grid">
              <div>
                <dt>占用人</dt>
                <dd>{{ d.occupancy_username || "未知" }}</dd>
              </div>
              <div>
                <dt>开始时间</dt>
                <dd>{{ formatRunnerTime(d.occupancy_start_at) }}</dd>
              </div>
              <div>
                <dt>{{ d.occupancy_kind === "reservation" ? "预占到期" : "结束时间" }}</dt>
                <dd>{{ d.occupancy_end_at ? formatRunnerTime(d.occupancy_end_at) : "任务完成时" }}</dd>
              </div>
              <div>
                <dt>{{ d.occupancy_kind === "job" ? "任务名称" : "预占用途" }}</dt>
                <dd>{{ d.occupancy_reason || "-" }}</dd>
              </div>
              <div class="occupancy-reference">
                <dt>{{ d.occupancy_kind === "job" ? "任务 ID" : "预占 ID" }}</dt>
                <dd class="mono" :title="d.occupancy_reference">{{ d.occupancy_reference || "-" }}</dd>
              </div>
            </dl>
          </aside>
          <small v-if="d.rejection_reason" class="managed-error">{{ d.rejection_reason }}</small>
        </div>
      </div>
      <div v-else-if="inventoryQuery.trim()" class="detail-empty">无匹配设备，请调整搜索</div>
      <div v-else-if="inventoryStatusFilter === 'pending'" class="detail-empty">
        当前无待注册设备。若刚完成登记，可在「已注册」查看；需要取消时切换到该页勾选。
      </div>
      <div v-else-if="inventoryStatusFilter === 'registered'" class="detail-empty">尚无已注册设备。</div>
      <div v-else class="detail-empty">未发现可管理设备。</div>
      <DataPager
        v-if="filteredInventory.length > NESTED_DEVICE_PAGE_SIZE || inventoryPage > 1"
        :total="filteredInventory.length"
        :page="inventoryPage"
        :page-size="inventoryPageSize"
        :loading="saving"
        @update:page="setInventoryPage"
        @update:page-size="setInventoryPageSize"
      />
    </template>
    <div v-else class="detail-empty">
      未发现已授权的 Android / iOS 设备。请检查 USB、adb 授权或 iOS 信任状态后重新扫描。
    </div>
    <p v-if="actionResult" class="device-action-result">{{ actionResult }}</p>
    <template #actions>
      <button type="button" class="small" :disabled="saving" @click="emit('close')">
        关闭
      </button>
      <button
        type="button"
        class="danger small"
        :disabled="saving || !checkedRegisteredUdids.length"
        :title="checkedRegisteredUdids.length ? '' : '请先在「已注册」或「全部」中勾选已登记设备'"
        @click="applyDeviceSelection('unregister')"
      >
        取消所选注册
      </button>
      <button
        type="button"
        class="primary small"
        :disabled="saving || !checkedPendingUdids.length"
        :title="checkedPendingUdids.length ? '' : '请勾选待注册设备；已登记设备不会重复提交'"
        @click="applyDeviceSelection('register')"
      >
        {{ saving ? "处理中…" : checkedPendingUdids.length ? `注册所选（${checkedPendingUdids.length}）` : "注册所选" }}
      </button>
    </template>
  </ApModal>
</template>

<style scoped>
.device-manager-toolbar,
.inventory-row-head {
  display: flex;
  align-items: center;
  gap: 0.65rem;
}

.device-manager-toolbar {
  justify-content: space-between;
  flex-wrap: wrap;
  margin-bottom: 0.75rem;
}

.inventory-search {
  flex: 1 1 10rem;
  min-width: 8rem;
}

.inventory-search input {
  width: 100%;
  min-width: 0;
  padding: 0.3rem 0.5rem;
  border: 1px solid var(--line);
  border-radius: var(--radius-md);
  background: var(--surface, var(--control-bg));
  color: inherit;
  font-size: 0.8rem;
}

.inventory-list {
  display: grid;
  max-height: min(52vh, 32rem);
  overflow: auto;
  border: 1px solid var(--line);
  border-radius: var(--radius-md);
}

.inventory-row {
  display: grid;
  gap: 0.55rem;
  padding: 0.7rem 0.8rem;
  border-bottom: 1px solid var(--line);
}

.inventory-row-head {
  min-width: 0;
  cursor: pointer;
}

.inventory-row:last-child {
  border-bottom: 0;
}

.inventory-row:hover {
  background: var(--surface-soft);
}

.inventory-row.unavailable {
  cursor: not-allowed;
  opacity: 0.68;
}

.inventory-row.unavailable .inventory-row-head {
  cursor: not-allowed;
}

.inventory-row-registered {
  opacity: 0.72;
  background: var(--surface-soft, rgba(0, 0, 0, 0.02));
}

.inventory-row-registered .inventory-row-head {
  cursor: pointer;
}

.inventory-status-chips {
  margin-bottom: 0.65rem;
}

.inventory-main {
  display: grid;
  min-width: 0;
  margin-right: auto;
}

.inventory-main strong,
.inventory-main small {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.inventory-main small,
.muted {
  color: var(--muted);
}

.occupancy-card {
  display: grid;
  gap: 0.65rem;
  margin-left: 2rem;
  padding: 0.7rem 0.8rem;
  border: 1px solid var(--warning-soft-border);
  border-radius: var(--radius-md);
  background: var(--warning-soft-bg);
}

.occupancy-card-head {
  display: flex;
  align-items: center;
  gap: 0.55rem;
  min-width: 0;
}

.occupancy-card-head strong {
  overflow: hidden;
  color: var(--warning-soft-fg);
  font-size: 0.82rem;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.occupancy-kind {
  flex: 0 0 auto;
  padding: 0.16rem 0.42rem;
  border: 1px solid var(--warning-soft-border);
  border-radius: var(--radius-sm);
  color: var(--warning-soft-fg);
  background: var(--surface);
  font-size: 0.68rem;
  font-weight: 700;
  letter-spacing: 0.04em;
}

.occupancy-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(10.5rem, 1fr));
  gap: 0.55rem 0.9rem;
  margin: 0;
}

.occupancy-grid > div {
  min-width: 0;
}

.occupancy-grid dt {
  margin-bottom: 0.12rem;
  color: var(--muted);
  font-size: 0.68rem;
}

.occupancy-grid dd {
  overflow: hidden;
  margin: 0;
  color: var(--text);
  font-size: 0.76rem;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.occupancy-reference {
  grid-column: 1 / -1;
}

.device-action-result {
  margin: 0.75rem 0 0;
  padding: 0.65rem 0.75rem;
  border-radius: var(--radius-md);
  background: var(--surface-soft);
  font-size: 0.78rem;
  line-height: 1.5;
}

.provision-field {
  display: grid;
  gap: 0.35rem;
  margin-bottom: 0.8rem;
}

.provision-field > span {
  font-size: 0.76rem;
  font-weight: 700;
}

.provision-field :deep(.ap-select) {
  width: 100%;
}

.device-org-box {
  margin: 0 0 0.75rem;
}

.device-org-box .hint,
.provision-field .hint {
  margin: 0.35rem 0 0;
  color: var(--muted);
  font-size: 0.76rem;
  line-height: 1.45;
}

.managed-error {
  margin: 0.4rem 0.9rem 0.75rem;
  font-size: 0.8rem;
  color: var(--bad);
}

.detail-empty {
  color: var(--muted);
  font-size: 0.82rem;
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

.chip-count {
  margin-left: 0.35rem;
  font-size: 0.68rem;
  font-weight: 700;
  opacity: 0.85;
}
</style>
