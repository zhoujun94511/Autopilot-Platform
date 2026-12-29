/**
 * 组织 / 项目动作。
 */
import { api, apiErrorMessage, getAuthSessionVersion, saveOrgId, type AuthUser } from "../api";
import { fetchAllOrgs } from "../api/orgs";
import { fetchAllProjects } from "../api/projects";
import { confirmDialog, notify } from "./useNotify";
import * as P from "./mcProjectsState";
import { form as jobForm, scheduleForm } from "./mcExecState";
import { watch, type Ref } from "vue";

export type ProjectsDeps = {
  user: Ref<AuthUser | null>;
  activeTab: Ref<string>;
  refreshForTab: (tab?: string) => Promise<void>;
};

let d: ProjectsDeps;
let orgRequestId = 0;
let projectRequestId = 0;
let restoringUserId: string | undefined;

export function resetWorkspace(userId?: string) {
  orgRequestId += 1;
  projectRequestId += 1;
  restoringUserId = userId;
  P.orgs.value = [];
  P.projects.value = [];
  saveOrgId("");
  P.filterOrgId.value = "";
  P.filterProjectId.value = "";
  P.memberForm.project_id = "";
  P.memberForm.username = "";
  P.memberForm.role = "member";
  P.memberMsg.value = "";
  P.projectForm.id = "";
  P.projectForm.name = "";
  P.projectMsg.value = "";
}

export function bindProjectsDeps(deps: ProjectsDeps): void {
  d = deps;
}

function requireDeps(): ProjectsDeps {
  if (!d) throw new Error("bindProjectsDeps() must be called before project actions");
  return d;
}

export async function refreshOrgs() {
  const deps = requireDeps();
  const userId = deps.user.value?.id;
  const requestId = ++orgRequestId;
  const authVersion = getAuthSessionVersion();
  try {
    const orgs = await fetchAllOrgs();
    if (requestId !== orgRequestId || userId !== deps.user.value?.id ||
        authVersion !== getAuthSessionVersion()) return;
    P.orgs.value = orgs;
  } catch {
    return;
  }
  if (restoringUserId && restoringUserId === userId) {
    restoringUserId = undefined;
    const saved = P.loadWorkspace(userId);
    const allowed = !saved.orgId || P.orgs.value.some(({ id }) => id === saved.orgId);
    saveOrgId(allowed ? saved.orgId : "");
    P.filterOrgId.value = allowed ? saved.orgId : "";
    P.filterProjectId.value = allowed ? saved.projectId : "";
    P.persistWorkspace(userId);
    return;
  }
  const oid = P.filterOrgId.value.trim();
  if (!oid) return;
  if (requireDeps().user.value?.role === "admin") return;
  if (!P.orgs.value.some((o) => o.id === oid)) {
    clearProjectSelection();
    P.projects.value = [];
    saveOrgId("");
    P.filterOrgId.value = "";
    P.persistWorkspace(userId);
    void refreshProjects();
  }
}

export async function refreshProjects(): Promise<{ clearedProject: boolean }> {
  const deps = requireDeps();
  const oid = P.filterOrgId.value.trim();
  const userId = deps.user.value?.id;
  const requestId = ++projectRequestId;
  const authVersion = getAuthSessionVersion();
  try {
    const projects = await fetchAllProjects(oid || undefined);
    if (requestId !== projectRequestId || oid !== P.filterOrgId.value.trim() ||
        userId !== deps.user.value?.id || authVersion !== getAuthSessionVersion()) {
      return { clearedProject: false };
    }
    P.projects.value = projects;
  } catch {
    return { clearedProject: false };
  }
  const pid = P.filterProjectId.value.trim();
  if (!pid) return { clearedProject: false };
  const hit = P.projects.value.find((p) => p.id === pid);
  const poid = hit?.org_id?.trim();
  // 不在可见列表，或与当前组织不一致 → 清空（防串租户）
  const invalid =
    !hit || (Boolean(oid) && Boolean(poid) && poid !== oid);
  if (!invalid) return { clearedProject: false };
  clearProjectSelection();
  P.persistWorkspace(userId);
  return { clearedProject: true };
}

function clearProjectSelection() {
  const pid = P.filterProjectId.value.trim();
  P.filterProjectId.value = "";
  if (P.memberForm.project_id === pid) P.memberForm.project_id = "";
  if (jobForm.project_id === pid) jobForm.project_id = "";
  if (scheduleForm.project_id === pid) scheduleForm.project_id = "";
}

export function selectOrg(id: string) {
  const deps = requireDeps();
  const oid = (id || "").trim();
  restoringUserId = undefined;
  const prev = P.filterOrgId.value.trim();
  if (oid === prev) {
    void refreshProjects();
    void deps.refreshForTab(deps.activeTab.value);
    return;
  }
  if (oid) {
    const pid = P.filterProjectId.value.trim();
    const project = P.projects.value.find((row) => row.id === pid);
    if (pid && project?.org_id?.trim() !== oid) {
      clearProjectSelection();
      notify("已切换组织，已清空原项目选择。", "warn");
    }
  }
  P.projects.value = [];
  saveOrgId(oid);
  P.filterOrgId.value = oid;
  P.persistWorkspace(deps.user.value?.id);
  void refreshProjects();
}

export function selectProject(id: string) {
  const pid = (id || "").trim();
  P.filterProjectId.value = pid;
  P.persistWorkspace(requireDeps().user.value?.id);
  jobForm.project_id = pid;
  P.memberForm.project_id = pid;
  scheduleForm.project_id = pid;
}

export async function onCreateProject(ev: Event) {
  ev.preventDefault();
  const oid = P.filterOrgId.value.trim();
  const authVersion = getAuthSessionVersion();
  const scopeVersion = P.workspaceScopeVersion.value;
  if (!oid) {
    P.projectMsg.value = "请先在顶栏选择组织 / 事业部，再创建项目";
    return;
  }
  const id = P.projectForm.id.trim();
  const name = P.projectForm.name.trim() || id;
  try {
    await api("/api/v1/projects", {
      method: "POST",
      body: JSON.stringify({
        id,
        name,
        org_id: oid,
      }),
    });
    if (
      oid !== P.filterOrgId.value.trim() ||
      authVersion !== getAuthSessionVersion() ||
      scopeVersion !== P.workspaceScopeVersion.value
    ) {
      return;
    }
    P.projectMsg.value = "已创建项目";
    selectProject(id);
    await refreshProjects();
  } catch (e) {
    if (
      authVersion === getAuthSessionVersion() &&
      scopeVersion === P.workspaceScopeVersion.value
    ) {
      P.projectMsg.value = apiErrorMessage(e);
    }
  }
}

export async function onAddMember(ev: Event) {
  ev.preventDefault();
  const pid = P.memberForm.project_id.trim();
  const authVersion = getAuthSessionVersion();
  const scopeVersion = P.workspaceScopeVersion.value;
  if (!pid) {
    P.memberMsg.value = "请先填写或选用项目";
    return;
  }
  const username = P.memberForm.username.trim();
  try {
    await api(`/api/v1/projects/${encodeURIComponent(pid)}/members`, {
      method: "POST",
      body: JSON.stringify({
        username,
        role: P.memberForm.role,
      }),
    });
    if (
      authVersion !== getAuthSessionVersion() ||
      scopeVersion !== P.workspaceScopeVersion.value
    ) {
      return;
    }
    P.memberMsg.value = `已添加成员 ${username}`;
    P.memberForm.username = "";
  } catch (e) {
    if (
      authVersion === getAuthSessionVersion() &&
      scopeVersion === P.workspaceScopeVersion.value
    ) {
      P.memberMsg.value = apiErrorMessage(e);
    }
  }
}

export async function onRemoveMember(userId: string) {
  const pid = P.memberForm.project_id.trim() || P.filterProjectId.value.trim();
  const authVersion = getAuthSessionVersion();
  const scopeVersion = P.workspaceScopeVersion.value;
  if (!pid) return;
  if (!(await confirmDialog("确认移除该项目成员？"))) return;
  if (
    authVersion !== getAuthSessionVersion() ||
    scopeVersion !== P.workspaceScopeVersion.value
  ) {
    return;
  }
  try {
    await api(
      `/api/v1/projects/${encodeURIComponent(pid)}/members/${encodeURIComponent(userId)}`,
      { method: "DELETE" },
    );
    if (
      authVersion === getAuthSessionVersion() &&
      scopeVersion === P.workspaceScopeVersion.value
    ) {
      P.memberMsg.value = "已移除成员";
    }
  } catch (e) {
    if (
      authVersion === getAuthSessionVersion() &&
      scopeVersion === P.workspaceScopeVersion.value
    ) {
      P.memberMsg.value = apiErrorMessage(e);
    }
  }
}

let projectFilterWatchInstalled = false;

/** 顶栏工作区切换后防抖刷新当前 Tab。 */
export function installProjectFilterWatcher(opts: {
  loggedIn: { readonly value: boolean };
}): void {
  if (projectFilterWatchInstalled) return;
  projectFilterWatchInstalled = true;
  let filterDebounce: number | undefined;
  watch([P.filterOrgId, P.filterProjectId, () => opts.loggedIn.value], ([, , loggedIn], [, , wasLoggedIn]) => {
    if (filterDebounce) window.clearTimeout(filterDebounce);
    if (!loggedIn || !wasLoggedIn) return;
    const authVersion = getAuthSessionVersion();
    filterDebounce = window.setTimeout(() => {
      if (!opts.loggedIn.value || authVersion !== getAuthSessionVersion()) return;
      const deps = requireDeps();
      void deps.refreshForTab(deps.activeTab.value);
    }, 400);
  });
}
