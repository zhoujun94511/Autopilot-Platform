/**
 * 登录 / SSO / 登出。
 */
import type { Ref } from "vue";
import {
  apiErrorMessage,
  beginAuthSession,
  bindSessionChange,
  ensureFreshSession,
  getAuthSessionVersion,
  hasRefreshSession,
  loadRefresh,
  noteRefreshCookieActive,
  postIdeHandoffConsume,
  postLogin,
  postLogout,
  saveJwt,
  saveRefresh,
  saveUser,
  tryRefreshSession,
  type AuthUser,
  type TokenPair,
} from "../api";
import * as S from "./mcSessionState";
import {
  runners,
  managedRunner,
  devices,
  dispatchDevices,
  deviceBoard,
  jobs,
  jobsListTotal,
  artifacts,
  appBuilds,
} from "./mcExecState";
import { closeJobLog, closeJobReport, resetReportComparison } from "./mcExecActions";
import { resolvePersonaLandingTab } from "./personaLanding";
import { filterProjectId, orgs } from "./mcProjectsState";
import { scopesForTab } from "./mcRefreshScopes";
import { closeRemoteDialog } from "./useRemoteSession";
import { reserveDialogState } from "./useReserveDialog";
import { clearTransientNotifications } from "./useNotify";
import { resetWorkspace } from "./mcProjectsActions";

export type SessionDeps = {
  activeTab: Ref<string>;
  waitForInitialRoute: () => Promise<void>;
  enforceRouteAccess: () => Promise<void>;
  refreshOrgs: () => Promise<void>;
  refreshProjects: () => Promise<void>;
  refreshForTab: (tab?: string) => Promise<void>;
  startPolling: () => void;
  stopPolling: () => void;
  onAuthChanged?: () => void;
  onAuthCleared?: () => void;
};

let d: SessionDeps;
let sessionChangeBound = false;
let lastPlatformBootId = "";
let workspaceUserId: string | undefined;

function prepareWorkspace(userId?: string) {
  if (userId === workspaceUserId) return;
  workspaceUserId = userId;
  resetWorkspace(userId);
}

export function bindSessionDeps(deps: SessionDeps): void {
  d = deps;
  if (!sessionChangeBound) {
    sessionChangeBound = true;
    bindSessionChange((session) => {
      if (!session) {
        S.jwt.value = "";
        S.user.value = null;
        clearAuthenticatedUi();
        return;
      }
      const nextUserId = session.user?.id || S.user.value?.id;
      if (S.loggedIn.value && nextUserId !== S.user.value?.id) {
        clearAuthenticatedUi();
      }
      prepareWorkspace(nextUserId);
      S.jwt.value = session.access_token;
      if (session.user) S.user.value = session.user;
      d?.onAuthChanged?.();
    });
  }
}

function requireDeps(): SessionDeps {
  if (!d) throw new Error("bindSessionDeps() must be called before session actions");
  return d;
}

function closeSessionOverlays() {
  closeRemoteDialog();
  reserveDialogState.value?.resolve(null);
  closeJobLog();
  closeJobReport();
  clearTransientNotifications();
}

function clearAuthenticatedUi() {
  S.loginForm.password = "";
  S.sessionHydrating.value = false;
  workspaceUserId = undefined;
  resetWorkspace();
  resetReportComparison();
  closeSessionOverlays();
  d.stopPolling();
  lastPlatformBootId = "";
  runners.value = [];
  managedRunner.value = null;
  devices.value = [];
  dispatchDevices.value = [];
  deviceBoard.value = null;
  jobs.value = [];
  jobsListTotal.value = 0;
  artifacts.value = [];
  appBuilds.value = [];
  d.onAuthCleared?.();
}

export async function refreshSsoStatus() {
  try {
    const [o, s] = await Promise.all([
      fetch("/api/v1/auth/oidc/status").then((r) => r.json()),
      fetch("/api/v1/auth/saml/status").then((r) => r.json()),
    ]);
    S.oidcEnabled.value = Boolean(o?.enabled);
    S.samlEnabled.value = Boolean(s?.enabled);
  } catch {
    S.oidcEnabled.value = false;
    S.samlEnabled.value = false;
  }
}

const SSO_INIT_STORAGE_KEY = "ap-mc-sso-init";
const SSO_PENDING_INVITE_KEY = "ap-mc-sso-pending-invite";

let ssoAlreadyHydrated = false;

function markSsoInitiated(provider: "oidc" | "saml") {
  try {
    sessionStorage.setItem(
      SSO_INIT_STORAGE_KEY,
      JSON.stringify({ provider, ts: Date.now() }),
    );
    const invite = new URLSearchParams(window.location.search).get("invite")?.trim();
    if (invite) {
      sessionStorage.setItem(SSO_PENDING_INVITE_KEY, invite);
    }
  } catch {
    /* ignore */
  }
}

function consumeSsoInitFlag() {
  try {
    sessionStorage.removeItem(SSO_INIT_STORAGE_KEY);
  } catch {
    /* ignore */
  }
}

function restorePendingInvite(url: URL) {
  try {
    const pending = (sessionStorage.getItem(SSO_PENDING_INVITE_KEY) || "").trim();
    sessionStorage.removeItem(SSO_PENDING_INVITE_KEY);
    if (pending && !url.searchParams.get("invite")) {
      url.searchParams.set("invite", pending);
    }
  } catch {
    /* ignore */
  }
}

export function onOidcLogin() {
  markSsoInitiated("oidc");
  window.location.href = "/api/v1/auth/oidc/start";
}

export function onSamlLogin() {
  markSsoInitiated("saml");
  window.location.href = "/api/v1/auth/saml/login";
}

function roleFromJwt(token: string, fallback: string): string {
  try {
    const part = token.split(".")[1];
    if (!part) return fallback;
    const b64 = part.replace(/-/g, "+").replace(/_/g, "/");
    const pad = b64 + "=".repeat((4 - (b64.length % 4)) % 4);
    const payload = JSON.parse(atob(pad)) as { role?: string };
    const role = (payload.role || "").trim();
    return role || fallback;
  } catch {
    return fallback;
  }
}

function clearSsoParams(url: URL, hashParams: URLSearchParams, searchParams: URLSearchParams) {
  ["oidc", "saml", "ide", "code", "access_token", "refresh_token", "username", "role", "user_id"].forEach(
    (k) => {
      searchParams.delete(k);
      hashParams.delete(k);
    },
  );
  const nextHash = hashParams.toString();
  url.hash = nextHash ? `#${nextHash}` : "";
  window.history.replaceState({}, "", url.pathname + url.search + url.hash);
}

export async function consumeSsoCallbackFromUrl(): Promise<boolean> {
  ssoAlreadyHydrated = false;
  const url = new URL(window.location.href);
  const hashRaw = url.hash.startsWith("#") ? url.hash.slice(1) : url.hash;
  const hashParams = new URLSearchParams(hashRaw);
  const searchParams = url.searchParams;
  const isIde =
    hashParams.get("ide") === "1" || searchParams.get("ide") === "1";
  const via =
    isIde ||
    hashParams.get("oidc") === "1" ||
    hashParams.get("saml") === "1" ||
    searchParams.get("oidc") === "1" ||
    searchParams.get("saml") === "1";
  if (!via) return false;

  const ideCode = (hashParams.get("code") || searchParams.get("code") || "").trim();
  if (isIde && ideCode) {
    clearSsoParams(url, hashParams, searchParams);
    try {
      const out = await postIdeHandoffConsume(ideCode);
      await applyAuthSession(out);
      ssoAlreadyHydrated = true;
      return true;
    } catch {
      return false;
    }
  }
  if (isIde) {
    // 旧版把 JWT 写进 hash：忽略，避免地址栏令牌继续生效
    clearSsoParams(url, hashParams, searchParams);
    return false;
  }

  consumeSsoInitFlag();
  const token =
    hashParams.get("access_token") || searchParams.get("access_token") || "";
  const refresh =
    hashParams.get("refresh_token") || searchParams.get("refresh_token") || "";
  const username =
    hashParams.get("username") || searchParams.get("username") || "";
  const user_id =
    hashParams.get("user_id") || searchParams.get("user_id") || "";
  const roleHint =
    hashParams.get("role") || searchParams.get("role") || "operator";
  if (!token || !username) return false;
  const role = roleFromJwt(token, roleHint);
  if (S.loggedIn.value) clearAuthenticatedUi();
  S.loginForm.password = "";
  beginAuthSession();
  prepareWorkspace(user_id);
  S.jwt.value = token;
  S.user.value = { id: user_id, username, role };
  saveJwt(token);
  if (refresh) saveRefresh(refresh);
  else noteRefreshCookieActive();
  saveUser(S.user.value);
  restorePendingInvite(url);
  clearSsoParams(url, hashParams, searchParams);
  requireDeps().onAuthChanged?.();
  return true;
}

export async function refreshHealth() {
  const authVersion = getAuthSessionVersion();
  const controller = new AbortController();
  const timeout = window.setTimeout(() => controller.abort(), 3_000);
  try {
    const response = await fetch("/health", { signal: controller.signal });
    if (!response.ok) throw new Error("Platform health check failed");
    const h = await response.json() as Record<string, unknown>;
    if (authVersion !== getAuthSessionVersion()) return false;
    S.healthOk.value = h.status === "ok";
    const bootId = String(h.platform_boot_id || "");
    const restarted = Boolean(bootId && lastPlatformBootId && bootId !== lastPlatformBootId);
    if (bootId) lastPlatformBootId = bootId;
    return restarted;
  } catch {
    if (authVersion === getAuthSessionVersion()) S.healthOk.value = false;
    return false;
  } finally {
    window.clearTimeout(timeout);
  }
}

export async function onLogin(ev: Event) {
  ev.preventDefault();
  S.loginError.value = "";
  try {
    const out = await postLogin(S.loginForm.username, S.loginForm.password);
    S.loginForm.password = "";
    await applyAuthSession(out);
  } catch (e) {
    S.loginError.value = apiErrorMessage(e);
  }
}

export async function applyAuthSession(
  accessOrPair: string | TokenPair,
  u?: AuthUser,
) {
  requireDeps();
  if (S.loggedIn.value) clearAuthenticatedUi();
  S.loginForm.password = "";
  beginAuthSession();
  const authVersion = getAuthSessionVersion();
  const nextUser = typeof accessOrPair === "string" ? u || S.user.value : accessOrPair.user;
  prepareWorkspace(nextUser?.id);
  S.sessionHydrating.value = true;
  const token = typeof accessOrPair === "string" ? accessOrPair : accessOrPair.access_token;
  const refresh = typeof accessOrPair === "string" ? undefined : accessOrPair.refresh_token;
  try {
    const hadRefreshBefore = hasRefreshSession();
    S.jwt.value = token;
    S.user.value = nextUser ?? null;
    saveJwt(token);
    saveUser(nextUser ?? null);
    if (refresh && (!hadRefreshBefore || loadRefresh())) {
      saveRefresh(refresh);
      await tryRefreshSession();
    }
    await finishAuthSession(authVersion);
  } finally {
    if (authVersion === getAuthSessionVersion()) S.sessionHydrating.value = false;
  }
}

async function finishAuthSession(authVersion: number) {
  const deps = requireDeps();
  const current = () => authVersion === getAuthSessionVersion() && S.loggedIn.value;
  if (!current()) return;
  deps.onAuthChanged?.();
  await deps.refreshOrgs();
  if (!current()) return;
  await deps.refreshProjects();
  if (!current()) return;
  await deps.enforceRouteAccess();
  if (!current()) return;
  // B2：仅当仍停在默认 dashboard 时按人设纠偏，不覆盖深链
  const cur = (deps.activeTab.value || "dashboard").trim() || "dashboard";
  if (cur === "dashboard") {
    const role = String(S.user.value?.role || "").trim();
    const isPlatformAdmin = role === "admin";
    const isOrgAdmin =
      isPlatformAdmin ||
      (orgs.value || []).some(
        (o) => o.my_role === "owner" || o.my_role === "admin",
      );
    const next = resolvePersonaLandingTab({
      isPlatformAdmin,
      isOrgAdmin,
      hasProjectSelected: Boolean(filterProjectId.value.trim()),
    });
    if (next !== cur) deps.activeTab.value = next;
  }
  await deps.refreshForTab(deps.activeTab.value || "dashboard");
  if (current()) deps.startPolling();
}

export async function onLogout() {
  const deps = requireDeps();
  closeSessionOverlays();
  deps.stopPolling();
  await postLogout();
}

export async function bootstrap() {
  const deps = requireDeps();
  S.sessionHydrating.value = true;
  void refreshSsoStatus();
  try {
    await deps.waitForInitialRoute();
    const fromSso = await consumeSsoCallbackFromUrl();
    if (fromSso && ssoAlreadyHydrated) {
      return;
    }
    if (!(fromSso || S.loggedIn.value || hasRefreshSession()) || !(await ensureFreshSession())) {
      void refreshHealth();
      return;
    }
    prepareWorkspace(S.user.value?.id);
    const authVersion = getAuthSessionVersion();
    await deps.refreshOrgs();
    if (authVersion !== getAuthSessionVersion()) return;
    await deps.refreshProjects();
    if (authVersion !== getAuthSessionVersion()) return;
    await deps.enforceRouteAccess();
    // The overview can show its loading state while the first scoped requests run.
    if (deps.activeTab.value === "dashboard") S.sessionHydrating.value = false;
    if (!scopesForTab(deps.activeTab.value).length) void refreshHealth();
    await deps.refreshForTab(deps.activeTab.value);
    deps.startPolling();
  } finally {
    S.sessionHydrating.value = false;
  }
}
