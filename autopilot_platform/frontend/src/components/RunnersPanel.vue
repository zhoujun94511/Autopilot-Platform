<script setup lang="ts">
import { computed, onDeactivated, ref, watch } from "vue";
import { storeToRefs } from "pinia";
import { useShellStore } from "../stores/shellStore";
import { useExecStore } from "../stores/execution";
import { useContextStore } from "../stores/context";
import { useCapabilities } from "../composables/useCapabilities";
import { loggedIn } from "../composables/mcSessionState";
import { workspaceScopeVersion } from "../composables/mcProjectsState";
import { notify, showCopyDialog } from "../composables/useNotify";
import { usePagedList } from "../composables/usePagedList";
import { listRunnersPage, OPS_LIST_PAGE_SIZE } from "../api/opsLists";
import {
  hiddenCapabilityCount,
  visibleCapabilities,
} from "../composables/useRunnersHelpers";
import {
  runnerHeartbeatHint,
  runnerHeartbeatTitle,
  runnerOnlineBadgeClass,
  runnerOnlineBadgeLabel,
  runnerSourceLabel,
} from "../utils/deviceDisplay";
import {
  api,
  apiErrorMessage,
  getAuthSessionVersion,
  type Runner,
  type RunnerDeviceInventory,
  type RunnerProvisionResult,
} from "../api";
import DataPager from "./common/DataPager.vue";
import ApModal from "./ApModal.vue";
import ApSelect from "./common/ApSelect.vue";
import RunnerDetailDrawer from "./runners/RunnerDetailDrawer.vue";
import RunnerDeviceManagerModal from "./runners/RunnerDeviceManagerModal.vue";

const props = defineProps<{
  compact?: boolean;
  embedded?: boolean;
}>();

const hideChromeTitle = computed(() => Boolean(props.embedded || props.compact));

const shell = useShellStore();
const exec = useExecStore();
const context = useContextStore();
const { runnersListVersion, managedRunner, runners, devices } = storeToRefs(exec);
const { filterOrgId, orgs } = storeToRefs(context);
const provisionOrgId = ref("");

const caps = useCapabilities();
const selectedRunner = ref<Runner | null>(null);
const showManagedLogs = ref(false);
const runnerFilter = ref<"online" | "all" | "offline">("online");
const deviceManagerOpen = ref(false);
const deviceManagerLoading = ref(false);
const deviceInventory = ref<RunnerDeviceInventory | null>(null);
const provisionOpen = ref(false);
const provisionSaving = ref(false);
const provisionRunnerId = ref("");
const provisionError = ref("");

const list = usePagedList<Runner>({
  immediate: false,
  pageSize: OPS_LIST_PAGE_SIZE,
  fetchPage: ({ page, pageSize }) =>
    listRunnersPage({
      page,
      pageSize,
    }),
});

const { items, total, page, pageSize, loading, hasLoaded, reload, setPage, setPageSize } = list;

watch(runnersListVersion, () => void reload(false));
watch(runnerFilter, () => {
  if (page.value !== 1) setPage(1);
});
watch(workspaceScopeVersion, () => {
  closeDetail();
  runnerFilter.value = "online";
  if (page.value !== 1) {
    setPage(1);
  } else {
    void reload(true);
  }
});
void reload(true);

const canManageRunners = computed(() => caps.canManageRunners);
const canManageOrgRunners = computed(() => caps.canManageOrgRunners);
const managed = computed(() => managedRunner.value);
const managedEnabled = computed(() => Boolean(managed.value?.enabled));
const managedRunning = computed(() => Boolean(managed.value?.running));

const runnersOnlineCount = computed(
  () => (runners.value || []).filter((r: Runner) => r.online).length,
);
const runnersOfflineCount = computed(
  () => (runners.value || []).filter((r: Runner) => !r.online).length,
);

const filteredRunners = computed(() => {
  const listItems = items.value || [];
  if (runnerFilter.value === "online") return listItems.filter((r) => r.online);
  if (runnerFilter.value === "offline") return listItems.filter((r) => !r.online);
  return listItems;
});

const RUNNER_FILTERS = [
  { value: "online" as const, label: "在线" },
  { value: "offline" as const, label: "已离线" },
  { value: "all" as const, label: "全部" },
];

function deviceCount(runnerId: string) {
  return devices.value.filter((d: { runner_id?: string }) => d.runner_id === runnerId).length;
}

const detailDevices = computed(() => {
  const r = selectedRunner.value;
  if (!r) return [];
  return devices.value.filter((d: { runner_id?: string }) => d.runner_id === r.runner_id);
});

function openDetail(r: Runner) {
  selectedRunner.value = r;
}
function closeDetail() {
  selectedRunner.value = null;
}
onDeactivated(closeDetail);

function runnerPresenceContext(r: Runner) {
  return {
    isManagedRow: isManagedRow(r),
    managedRunning: managedRunning.value,
  };
}

function isManagedRow(r: Runner) {
  return Boolean(managed.value?.runner_id && r.runner_id === managed.value.runner_id);
}

function canManageRunnerRow(r: Runner) {
  if (canManageRunners.value) return true;
  if (!canManageOrgRunners.value) return false;
  if (isManagedRow(r) || r.registration_source === "managed" || r.registration_source === "ide") return false;
  const roid = (r.org_id || "").trim();
  const curOrg = filterOrgId.value.trim();
  return Boolean(roid && (!curOrg || roid === curOrg));
}

function findRunner(runnerId: string): Runner | undefined {
  const id = (runnerId || "").trim();
  if (!id) return undefined;
  return (
    (runners.value || []).find((r) => r.runner_id === id) ||
    (items.value || []).find((r) => r.runner_id === id)
  );
}

function orgLabel(orgId: string): string {
  const oid = (orgId || "").trim();
  if (!oid) return "";
  const hit = (orgs.value || []).find((o) => o.id === oid);
  return hit?.name ? `${hit.name}（${oid}）` : oid;
}

function defaultOrgId(preferred = ""): string {
  const pref = preferred.trim();
  if (pref) return pref;
  const bar = filterOrgId.value.trim();
  if (bar) return bar;
  if ((orgs.value || []).length === 1) return orgs.value[0].id;
  return "";
}

const orgOptions = computed(() =>
  (orgs.value || []).map((o) => ({
    value: o.id,
    label: o.name ? `${o.name}（${o.id}）` : o.id,
  })),
);

const boundDeviceOrgId = computed(() => {
  const inventory = deviceInventory.value;
  if (!inventory) return "";
  return (
    (inventory.org_id || "").trim() ||
    (findRunner(inventory.runner_id)?.org_id || "").trim()
  );
});

const defaultDeviceRegisterOrgId = computed(() => {
  const inventory = deviceInventory.value;
  if (!inventory) return defaultOrgId();
  return defaultOrgId(
    (inventory.org_id || "").trim() ||
      (findRunner(inventory.runner_id)?.org_id || "").trim(),
  );
});

const willStartManagedOnRegister = computed(() => {
  const inventory = deviceInventory.value;
  if (!inventory) return false;
  return (
    inventory.runner_id === (managed.value?.runner_id || "managed-local") &&
    !managedRunning.value
  );
});

async function loadDeviceInventory(runnerId: string, probe = false) {
  deviceManagerLoading.value = true;
  try {
    const path = probe
      ? "/api/v1/runners/managed/device-probe"
      : `/api/v1/runners/${encodeURIComponent(runnerId)}/device-inventory`;
    deviceInventory.value = await api<RunnerDeviceInventory>(path, {
      method: probe ? "POST" : "GET",
    });
    deviceManagerOpen.value = true;
  } catch (e) {
    notify(apiErrorMessage(e), "error");
  } finally {
    deviceManagerLoading.value = false;
  }
}

function openProvision() {
  provisionRunnerId.value = `runner-${Math.random().toString(36).slice(2, 8)}`;
  provisionOrgId.value = defaultOrgId();
  provisionError.value = "";
  provisionOpen.value = true;
}

async function provisionRunner() {
  const authVersion = getAuthSessionVersion();
  const workspace = workspaceScopeVersion.value;
  const current = () =>
    loggedIn.value &&
    authVersion === getAuthSessionVersion() &&
    workspace === workspaceScopeVersion.value;
  const runnerId = provisionRunnerId.value.trim();
  const orgId = provisionOrgId.value.trim();
  provisionError.value = "";
  if (!runnerId || !orgId) {
    provisionError.value = "请选择归属组织并填写节点 ID";
    return;
  }
  provisionSaving.value = true;
  try {
    const out = await api<RunnerProvisionResult>("/api/v1/runners/provision", {
      method: "POST",
      body: JSON.stringify({ runner_id: runnerId, org_id: orgId, project_ids: [] }),
    });
    if (!current()) return;
    provisionOpen.value = false;
    const tokenLine = out.api_token ? `MC_RUNNER_TOKEN=${out.api_token}` : "";
    const copyBlock = [
      tokenLine ? `# 一次性令牌（请先设置环境变量，仅显示这一次）\n${tokenLine}` : "",
      `# 启动命令\n${out.command}`,
    ]
      .filter(Boolean)
      .join("\n\n");
    await showCopyDialog(copyBlock, {
      title: "远程 Runner 令牌与启动命令",
      text: "以下 MC_RUNNER_TOKEN 为一次性密钥，关闭后无法再次查看！请先在插手机的那台电脑上设置环境变量 MC_RUNNER_TOKEN，再执行启动命令（不要在 Platform 服务器上执行）。关窗口会掉线，机房请做成开机自启。之后可在 Web 管理该节点设备。",
    });
    if (current()) await shell.refreshScopes(["runners"]);
  } catch (e) {
    if (current()) notify(apiErrorMessage(e), "error");
  } finally {
    provisionSaving.value = false;
  }
}
</script>

<template>
  <section class="panel page-stack runners-panel" :class="{ compact: hideChromeTitle, embedded: props.embedded || props.compact }">
    <header v-if="!hideChromeTitle" class="page-hero">
      <div class="page-hero-copy">
        <h2>执行节点</h2>
      </div>
      <div class="page-hero-actions">
        <button
          v-if="canManageOrgRunners"
          type="button"
          class="primary small"
          @click="openProvision"
          title="预配节点并生成一次性启动命令"
        >
          接入新节点
        </button>
        <button
          type="button"
          class="small"
          @click="shell.refreshForTab('devices')"
          title="刷新节点和设备状态"
        >
          刷新
        </button>
      </div>
    </header>

    <details v-if="canManageRunners" class="managed-box" :open="managedEnabled">
      <summary class="managed-summary">
        <span class="managed-summary-leading">
          <strong>Platform 同机托管</strong>
          <span
            class="status-badge"
            :class="managedRunning ? 'status-succeeded' : managedEnabled ? 'status-failed' : ''"
          >
            {{ !managedEnabled ? "未启用" : managedRunning ? "运行中" : "未运行" }}
          </span>
        </span>
        <span v-if="managedRunning && managed?.pid" class="mono muted-chip">PID {{ managed.pid }}</span>
        <span v-if="managed?.runner_id" class="mono muted-chip">{{ managed.runner_id }}</span>
      </summary>
      <div class="managed-head">
        <div class="managed-actions">
          <button
            v-if="managedEnabled"
            type="button"
            class="primary small"
            :disabled="deviceManagerLoading"
            @click="loadDeviceInventory(managed?.runner_id || 'managed-local', true)"
          >
            管理测试设备
          </button>
          <button
            v-if="managedEnabled"
            type="button"
            class="small"
            :disabled="managedRunning"
            title="在这台电脑上启动执行程序"
            @click="exec.onStartManagedRunner"
          >
            启动本机托管
          </button>
          <button
            v-if="managedEnabled"
            type="button"
            class="danger small"
            :disabled="!managedRunning"
            @click="exec.onStopManagedRunner"
          >
            停止
          </button>
          <button
            v-if="managedEnabled"
            type="button"
            class="small"
            :disabled="!managed?.log_tail?.length"
            @click="showManagedLogs = !showManagedLogs"
          >
            {{ showManagedLogs ? "收起日志" : "日志" }}
          </button>
        </div>
      </div>
      <p v-if="!managedEnabled" class="managed-hint">
        未启用：设置 <code>MC_ALLOW_MANAGED_RUNNER=1</code> 且 Platform 绑定 loopback。
      </p>
      <p v-if="managed?.last_error" class="managed-error">最近错误：{{ managed.last_error }}</p>
      <pre v-if="showManagedLogs && managed?.log_tail?.length" class="managed-log">{{ managed.log_tail.join("\n") }}</pre>
    </details>

    <div class="runner-list-toolbar">
      <div class="filter-chips runner-filter-chips" role="tablist" aria-label="执行节点筛选">
        <button
          v-for="f in RUNNER_FILTERS"
          :key="f.value"
          type="button"
          role="tab"
          class="filter-chip"
          :class="{ active: runnerFilter === f.value }"
          :aria-selected="runnerFilter === f.value"
          @click="runnerFilter = f.value"
        >
          {{ f.label }}
          <span v-if="f.value === 'online' && runnersOnlineCount" class="chip-count">{{ runnersOnlineCount }}</span>
          <span v-else-if="f.value === 'offline' && runnersOfflineCount" class="chip-count muted">{{ runnersOfflineCount }}</span>
        </button>
      </div>
      <button
        v-if="canManageRunners"
        type="button"
        class="maintenance-action"
        @click="exec.onReclaimStale"
        title="仅处理超时后仍卡住的任务"
      >
        回收超时任务
      </button>
    </div>

    <div v-if="filteredRunners.length" class="table-wrap runner-table-wrap">
      <table class="runner-table">
        <thead>
          <tr>
            <th>节点</th>
            <th>状态与心跳</th>
            <th>在线设备</th>
            <th>能力</th>
            <th>令牌</th>
            <th v-if="canManageOrgRunners" class="actions-col">操作</th>
          </tr>
        </thead>
        <tbody>
          <tr
            v-for="r in filteredRunners"
            :key="r.runner_id"
            class="runner-row"
            :class="{ managed: isManagedRow(r) }"
          >
            <td class="runner-identity">
              <button type="button" class="linkish-id" @click="openDetail(r)" title="查看节点详情与设备">
                {{ r.runner_id }}
              </button>
              <span
                class="pill source-pill"
                :class="{ ok: isManagedRow(r) && managedRunning }"
              >{{ runnerSourceLabel(r.registration_source) }}</span>
              <small>{{ r.hostname || "未上报主机名" }}</small>
            </td>
            <td class="runner-state-cell">
              <div class="runner-state-stack">
                <span
                  class="status-badge"
                  :class="runnerOnlineBadgeClass(r, runnerPresenceContext(r))"
                >
                  {{ runnerOnlineBadgeLabel(r, runnerPresenceContext(r)) }}
                </span>
                <span class="last-seen" :title="runnerHeartbeatTitle(r.last_heartbeat_at)">
                  {{ runnerHeartbeatHint(r, runnerPresenceContext(r)) }}
                </span>
              </div>
            </td>
            <td class="mono device-count-cell">{{ deviceCount(r.runner_id) }} 台</td>
            <td>
              <div class="capabilities-tags" :title="(r.capabilities || []).join(', ')">
                <span v-for="cap in visibleCapabilities(r)" :key="cap" class="cap-tag">{{ cap }}</span>
                <span v-if="hiddenCapabilityCount(r)" class="cap-more">+{{ hiddenCapabilityCount(r) }}</span>
                <span v-if="!r.capabilities || !r.capabilities.length">-</span>
              </div>
            </td>
            <td>
              <span class="token-state" :class="{ issued: r.has_token }">
                {{ r.has_token ? "已签发" : "未签发" }}
              </span>
            </td>
            <td v-if="canManageOrgRunners" class="actions-col">
              <div class="runner-actions">
                <button
                  v-if="canManageRunnerRow(r)"
                  type="button"
                  class="small quiet-action"
                  @click="loadDeviceInventory(r.runner_id)"
                >
                  管理设备
                </button>
                <button
                  v-if="canManageRunners"
                  type="button"
                  class="small quiet-action"
                  @click="exec.onIssueRunnerToken(r.runner_id)"
                >
                  {{ r.has_token ? "轮换令牌" : "签发令牌" }}
                </button>
                <button
                  v-if="canManageRunnerRow(r)"
                  type="button"
                  class="small danger-link"
                  @click="exec.onDeregisterRunner(r)"
                  :title="
                    isManagedRow(r)
                      ? '注销登记；若要停进程请先点「停止」'
                      : '远程节点仅支持注销登记，无法由网页杀远端进程'
                  "
                >
                  注销
                </button>
              </div>
            </td>
          </tr>
        </tbody>
      </table>
    </div>

    <section v-else-if="hasLoaded" class="runner-empty-panel">
      <div class="empty-guide">
        <template v-if="runnerFilter === 'online' && runnersOfflineCount > 0">
          <p>当前无在线执行节点。</p>
          <p class="hint">
            <button type="button" class="linkish-inline" @click="runnerFilter = 'offline'">
              查看离线节点 ({{ runnersOfflineCount }})
            </button>
          </p>
        </template>
        <template v-else-if="runnerFilter === 'offline'">
          <p>暂无离线注册记录。</p>
        </template>
        <template v-else-if="!items.length">
          <p>暂无可用的执行节点。</p>
          <p v-if="canManageOrgRunners" class="hint">使用上方「接入新节点」或本机托管。</p>
          <p v-else class="hint">请联系管理员接入后再发起批跑。</p>
        </template>
        <template v-else>
          <p>无匹配节点。</p>
          <p class="hint">
            <button type="button" class="linkish-inline" @click="runnerFilter = 'all'">查看全部</button>
          </p>
        </template>
      </div>
    </section>

    <DataPager
      v-if="total > 0 && (runnerFilter === 'all' || filteredRunners.length > 0)"
      :total="total"
      :page="page"
      :page-size="pageSize"
      :loading="loading"
      @update:page="setPage"
      @update:page-size="setPageSize"
    />

    <RunnerDetailDrawer
      :runner="selectedRunner"
      :devices="detailDevices"
      :is-managed="selectedRunner ? isManagedRow(selectedRunner) : false"
      :managed-running="managedRunning"
      :org-label="selectedRunner ? orgLabel(selectedRunner.org_id || '') : ''"
      @close="closeDetail"
    />

    <RunnerDeviceManagerModal
      :open="deviceManagerOpen"
      :inventory="deviceInventory"
      :bound-org-id="boundDeviceOrgId"
      :default-org-id="defaultDeviceRegisterOrgId"
      :org-options="orgOptions"
      :can-ops="caps.canOps"
      :will-start-managed="willStartManagedOnRegister"
      :org-label-fn="orgLabel"
      @close="deviceManagerOpen = false"
      @update:inventory="deviceInventory = $event"
    />

    <ApModal
      v-if="provisionOpen"
      title="创建远程执行节点"
      description="每台插手机的电脑一个节点。生成的命令请在那台电脑上执行，不要在运行 Platform 的服务器上执行。"
      wide
      :close-on-backdrop="!provisionSaving"
      @close="provisionOpen = false"
    >
      <label class="provision-field">
        <span>归属组织</span>
        <ApSelect
          v-model="provisionOrgId"
          :options="orgOptions"
          placeholder="选择节点归属组织"
          aria-label="远程节点归属组织"
        />
      </label>
      <p v-if="!orgOptions.length" class="hint">
        创建远程节点需要先有组织。
        <template v-if="caps.canCreateOrg">请到「组织 / 事业部」新建后再回来。</template>
        <template v-else>请联系平台管理员创建组织。</template>
      </p>
      <label class="provision-field">
        <span>节点 ID</span>
        <input v-model.trim="provisionRunnerId" data-autofocus maxlength="128" placeholder="例如 lab-shanghai-01" />
      </label>
      <p class="hint">
        节点 ID 建议 <code>lab-地点-机器</code>。提交后启动命令只显示一次，请复制到插手机的电脑执行。
        关窗口会掉线；机房请用系统服务开机自启。节点必须归属组织；之后注册设备仍不绑项目。
      </p>
      <p v-if="provisionError" class="ap-field-error" role="alert">{{ provisionError }}</p>
      <template #actions>
        <button type="button" class="small" :disabled="provisionSaving" @click="provisionOpen = false">取消</button>
        <button
          type="button"
          class="primary small"
          :disabled="provisionSaving || !provisionOrgId || !provisionRunnerId.trim()"
          @click="provisionRunner"
        >
          {{ provisionSaving ? "正在创建…" : "创建并生成命令" }}
        </button>
      </template>
    </ApModal>
  </section>
</template>

<style scoped>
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

.provision-field .hint {
  margin: 0.35rem 0 0;
  color: var(--muted);
  font-size: 0.76rem;
  line-height: 1.45;
}

.onboarding-note {
  grid-column: 1 / -1;
  padding-top: 0.65rem;
  border-top: 1px solid var(--line);
}

.managed-box {
  margin: 0 0 0.85rem;
  border: 1px solid var(--line);
  border-radius: var(--radius-md);
  background: var(--surface-soft, var(--control-bg));
}

.managed-summary {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: flex-start;
  gap: 0.45rem 0.65rem;
  padding: 0.7rem 0.9rem;
  cursor: pointer;
  list-style: none;
}

.managed-summary-leading {
  display: inline-flex;
  align-items: center;
  gap: 0.55rem;
}

.managed-summary::-webkit-details-marker {
  display: none;
}

.managed-summary small {
  color: var(--muted);
  font-size: 0.74rem;
}

.managed-head {
  padding: 0 0.9rem 0.75rem;
  border-top: 1px solid var(--line);
}

.managed-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 0.4rem;
  padding-top: 0.55rem;
}

.managed-hint {
  margin: 0.55rem 0.9rem 0.75rem;
  font-size: 0.8rem;
  color: var(--muted);
  line-height: 1.45;
}

.managed-hint code {
  font-size: 0.85em;
}

.managed-error {
  margin: 0.4rem 0.9rem 0.75rem;
  font-size: 0.8rem;
  color: var(--bad);
}

.managed-log {
  margin: 0.55rem 0.9rem 0.9rem;
  max-height: 12rem;
  overflow: auto;
  padding: 0.55rem 0.65rem;
  font-size: 0.72rem;
  line-height: 1.4;
  background: var(--control-bg);
  border: 1px solid var(--line);
  border-radius: var(--radius-md);
  white-space: pre-wrap;
  word-break: break-all;
}

.muted-chip {
  font-size: 0.72rem;
  color: var(--muted);
  background: var(--control-bg);
  border: 1px solid var(--line);
  padding: 0.1rem 0.4rem;
  border-radius: 4px;
}

.source-pill,
.managed-pill {
  margin-left: 0.35rem;
  font-size: 0.68rem;
}

.capabilities-tags {
  display: flex;
  flex-wrap: wrap;
  gap: 0.35rem;
}

.cap-more {
  color: var(--muted);
  font-size: 0.72rem;
  font-weight: 650;
  padding: 0.1rem 0.15rem;
}

.runner-actions {
  display: flex;
  gap: 0.4rem;
  flex-wrap: wrap;
  justify-content: flex-end;
}

.device-count-cell {
  text-align: center;
  font-weight: 600;
}

.cap-tag {
  font-size: 0.72rem;
  background-color: var(--control-bg);
  border: 1px solid var(--line);
  padding: 0.1rem 0.4rem;
  border-radius: 4px;
  color: var(--muted);
}

.runner-list-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 1rem;
  margin: 0.65rem 0 0.7rem;
}

.runner-table {
  table-layout: fixed;
}

.runner-table th:nth-child(1) { width: 27%; }
.runner-table th:nth-child(2) { width: 15%; }
.runner-table th:nth-child(3) { width: 8%; }
.runner-table th:nth-child(4) { width: 25%; }
.runner-table th:nth-child(5) { width: 10%; }
.runner-table th:nth-child(6) { width: 15%; }

.runner-identity {
  min-width: 0;
}

.runner-identity .linkish-id {
  display: block;
  max-width: 100%;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  text-align: left;
  font-family: var(--font-mono, monospace);
}

.runner-identity small {
  display: block;
  margin-top: 0.25rem;
  color: var(--muted);
  font-size: 0.72rem;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.runner-state-cell {
  vertical-align: top;
}

.runner-state-stack {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 0.32rem;
}

.last-seen {
  color: var(--muted);
  font-size: 0.72rem;
  white-space: nowrap;
}

.token-state {
  color: var(--muted);
  font-size: 0.74rem;
  white-space: nowrap;
}

.token-state.issued {
  color: var(--ok-soft-fg);
}

.actions-col {
  text-align: right;
}

.quiet-action,
.danger-link,
.maintenance-action {
  background: transparent;
  box-shadow: none;
}

.danger-link,
.maintenance-action {
  border-color: transparent;
  color: var(--muted);
}

.danger-link:hover,
.maintenance-action:hover {
  color: var(--bad);
  background: var(--danger-soft-bg);
}

.maintenance-action {
  appearance: none;
  padding: 0.35rem 0.45rem;
  font: inherit;
  font-size: 0.75rem;
  cursor: pointer;
  border-radius: var(--radius-sm, 4px);
}

.empty-guide {
  display: flex;
  flex-direction: column;
  align-items: stretch;
  gap: 0.4rem;
  text-align: left;
  max-width: 42rem;
  width: 100%;
  margin: 0.5rem auto;
  min-width: 0;
  line-height: 1.5;
}

.runner-empty-panel {
  margin-top: 0.75rem;
  padding: 1rem 1.1rem;
  border: 1px dashed var(--line-soft);
  border-radius: var(--radius-lg, 8px);
  background: var(--surface-soft);
}
.empty-guide .hint {
  margin: 0;
  opacity: 0.9;
  font-size: 0.86rem;
  white-space: normal;
  overflow-wrap: break-word;
}
.empty-guide ul {
  display: flex;
  flex-direction: column;
  gap: 0.3rem;
  margin: 0.15rem 0 0;
  padding-left: 1.35rem;
}
.empty-guide li {
  display: list-item;
  white-space: normal;
}
.empty-guide code {
  font-size: 0.85em;
  word-break: break-all;
}

.linkish-id {
  background: none;
  border: none;
  padding: 0;
  font: inherit;
  color: var(--accent-text, #1565c0);
  cursor: pointer;
  text-decoration: underline;
}

.panel.compact {
  border: none;
  box-shadow: none;
  background: transparent;
  padding: 0;
}

.panel.compact .compact-title {
  margin: 0;
  font-size: 0.95rem;
  font-weight: 700;
  color: var(--text);
}

.runner-filter-chips {
  margin: 0;
}

.chip-count {
  margin-left: 0.35rem;
  font-size: 0.68rem;
  font-weight: 700;
  opacity: 0.85;
}

.chip-count.muted {
  opacity: 0.65;
}

.heartbeat-cell {
  font-size: 0.75rem;
  color: var(--muted);
  white-space: nowrap;
}

@media (max-width: 980px) {
  .runner-table th:nth-child(4),
  .runner-table td:nth-child(4) {
    display: none;
  }

  .runner-table th:nth-child(1) { width: 34%; }
  .runner-table th:nth-child(2) { width: 20%; }
  .runner-table th:nth-child(3) { width: 10%; }
  .runner-table th:nth-child(5) { width: 14%; }
  .runner-table th:nth-child(6) { width: 22%; }
}

@media (max-width: 700px) {
  .runner-list-toolbar {
    align-items: stretch;
    flex-direction: column;
  }

  .runner-table-wrap {
    overflow-x: auto;
  }

  .runner-table {
    min-width: 42rem;
  }
}

.linkish-inline {
  appearance: none;
  border: none;
  background: none;
  padding: 0;
  margin: 0 0.15rem;
  color: var(--accent-text, #1565c0);
  cursor: pointer;
  font: inherit;
  text-decoration: underline;
}
</style>
