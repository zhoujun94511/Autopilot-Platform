/**
 * 组织 / 项目上下文状态（单一真源）。
 * useMcStore 与 useContextStore / useProjectsStore 共用。
 */
import { reactive, ref, watch } from "vue";
import type { Organization } from "../api/orgs";

export type ProjectRow = {
  id: string;
  name: string;
  my_role?: string;
  org_id?: string;
  description?: string;
};

const WORKSPACE_STORAGE_KEY = "ap.mc.workspace.v1";
type Workspace = { orgId: string; projectId: string };

function workspaceStorageKey(userId: string): string {
  return `${WORKSPACE_STORAGE_KEY}:${encodeURIComponent(userId)}`;
}

export function loadWorkspace(userId: string): Workspace {
  try {
    const saved = JSON.parse(localStorage.getItem(workspaceStorageKey(userId)) || "null") as Partial<Workspace> | null;
    return { orgId: String(saved?.orgId ?? "").trim(), projectId: String(saved?.projectId ?? "").trim() };
  } catch {
    return { orgId: "", projectId: "" };
  }
}

export function persistWorkspace(userId: string | undefined) {
  if (!userId) return;
  try {
    localStorage.setItem(workspaceStorageKey(userId), JSON.stringify({
      orgId: filterOrgId.value,
      projectId: filterProjectId.value,
    } satisfies Workspace));
  } catch {
    /* ignore */
  }
}

export const projectForm = reactive({ id: "", name: "" });
export const projects = ref<ProjectRow[]>([]);
export const projectMsg = ref("");
export const memberForm = reactive({ project_id: "", username: "", role: "member" });
export const memberMsg = ref("");

export const filterProjectId = ref("");
export const filterOrgId = ref("");
export const orgs = ref<Organization[]>([]);

export const workspaceScopeVersion = ref(0);
watch([filterOrgId, filterProjectId], () => {
  workspaceScopeVersion.value += 1;
}, { flush: "sync" });
