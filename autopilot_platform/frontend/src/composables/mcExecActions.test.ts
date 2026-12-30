import { afterEach, expect, it, vi } from "vitest";
import { nextTick } from "vue";
import * as Api from "../api";
import * as Actions from "./mcExecActions";
import * as State from "./mcExecState";
import { jwt, loginForm, user } from "./mcSessionState";
import { applyAuthSession } from "./mcSessionActions";
import { filterOrgId, filterProjectId } from "./mcProjectsState";
import { notifyConfirm, notifyCopy, notifyPrompt } from "./useNotify";
import * as Notify from "./useNotify";
import "./platformRuntime";

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((complete) => { resolve = complete; });
  return { promise, resolve };
}

function enterSession(id: string) {
  Api.beginAuthSession();
  jwt.value = "test-login";
  user.value = { id, username: id, role: "admin" };
}

afterEach(async () => {
  Api.clearSession();
  localStorage.clear();
  await nextTick();
  vi.restoreAllMocks();
});

function artifact(id: string, projectId: string): Api.Artifact {
  return { id, project_id: projectId, name: id, filename: id + ".zip", size_bytes: 1, uploaded_by: "operator" };
}

it.each([
  ["success", "已取消任务 job-1234…"],
  ["error", "取消请求失败"],
] as const)("reports a confirmed job cancellation via the %s notification", async (kind, expected) => {
  const notify = vi.spyOn(Notify, "notify").mockImplementation(() => {});
  const request = vi.spyOn(Api, "api").mockResolvedValue({});
  if (kind === "error") request.mockRejectedValueOnce(new Error("取消请求失败"));
  const priorMessage = State.jobMsg.value;
  const cancelling = Actions.onCancelJob("job-12345678");
  expect(notifyConfirm.value).not.toBeNull();
  notifyConfirm.value?.resolve(true);
  await cancelling;
  expect(request).toHaveBeenCalledWith("/api/v1/jobs/job-12345678/cancel", { method: "POST" });
  expect(notify).toHaveBeenCalledExactlyOnceWith(expected, kind);
  expect(State.jobMsg.value).toBe(priorMessage);
});

it("drops project-bound selections when switching workspaces, including pending entry loads", async () => {
  enterSession("operator");
  filterProjectId.value = "A";
  const pending = deferred<unknown>();
  vi.spyOn(Api, "api").mockImplementation(() => pending.promise as never);
  Object.assign(State.form, {
    artifact_id: "A-zip", project_dir: "A-dir", app_build_id: "A-app", device_udids: "A-device",
    preferred_runner_id: "A-runner", entry_paths: ["A.tc"], webhook_url: "https://example.test/A",
  });
  filterProjectId.value = "B";
  pending.resolve([{ name: "A", path: "A.tc", kind: "case" }]);
  await nextTick();
  expect(State.form).toMatchObject({
    project_id: "B", artifact_id: "", project_dir: "", app_build_id: "", device_udids: "",
    preferred_runner_id: "", entry_paths: [], webhook_url: "",
  });
  expect(State.artifactEntries.value).toEqual([]);
});

it("submits only entries from the active artifact after its list loads successfully", async () => {
  enterSession("operator");
  filterProjectId.value = "P";
  State.form.project_id = "P";
  State.form.platform = "http";
  State.artifacts.value = [artifact("A", "P"), artifact("B", "P")];
  const first = deferred<unknown>();
  const second = deferred<unknown>();
  const sent: unknown[] = [];
  const entries = (name: string) => [{ path: name + ".tc", name, kind: "case" }];
  vi.spyOn(Api, "api").mockImplementation(async (path, init) => {
    if (path.endsWith("/A/entries")) return await first.promise as never;
    if (path.endsWith("/B/entries")) return await second.promise as never;
    if (path === "/api/v1/jobs" && init?.method === "POST") sent.push(JSON.parse(String(init.body)));
    return { id: "job" } as never;
  });
  State.form.artifact_id = "A";
  first.resolve(entries("one"));
  await vi.waitFor(() => expect(State.form.entry_paths).toEqual(["one.tc"]));
  State.form.artifact_id = "B";
  expect(State.form.entry_paths).toEqual([]);
  await Actions.onCreateJob(new Event("submit"));
  expect(sent).toEqual([]);
  second.resolve(entries("two"));
  await vi.waitFor(() => expect(Actions.jobSourceError.value).toBe(""));
  await Actions.onCreateJob(new Event("submit"));
  expect(sent).toEqual([expect.objectContaining({ artifact_id: "B", project_id: "P", entry_paths: ["two.tc"] })]);
});

it("blocks empty and failed entry lists and permits a successful retry", async () => {
  enterSession("operator");
  State.form.project_id = "P";
  State.form.platform = "http";
  State.artifacts.value = [artifact("A", "P")];
  const request = vi.spyOn(Api, "api").mockRejectedValueOnce(new Error("offline"));
  State.form.artifact_id = "A";
  await vi.waitFor(() => expect(State.artifactEntriesError.value).toBeTruthy());
  await Actions.onCreateJob(new Event("submit"));
  expect(request).toHaveBeenCalledTimes(1);
  request.mockResolvedValueOnce([]);
  await Actions.loadArtifactEntries();
  await Actions.onCreateJob(new Event("submit"));
  expect(request).toHaveBeenCalledTimes(2);
  request.mockResolvedValueOnce([{ name: "one", path: "one.tc", kind: "case" }]);
  await Actions.loadArtifactEntries();
  expect(Actions.jobSourceError.value).toBe("");
});

it("keeps explicitly cleared schedule fields in the edit request", async () => {
  enterSession("operator");
  State.scheduleEditId.value = "weekly";
  Object.assign(State.scheduleForm, {
    project_id: "P", platform: "android", artifact_id: "", app_build_id: "",
    preferred_runner_id: "", project_dir: "new-dir",
  });
  const request = vi.spyOn(Api, "api").mockResolvedValue({});
  await Actions.onCreateSchedule(new Event("submit"));
  const update = request.mock.calls.find(([path, init]) => path.endsWith("/weekly") && init?.method === "PATCH");
  expect(JSON.parse(String(update?.[1]?.body))).toMatchObject({
    artifact_id: null, app_build_id: null, preferred_runner_id: null, project_dir: "new-dir",
  });
});

it("keeps the current project's draft when a saved run belongs to another project", async () => {
  enterSession("operator");
  filterProjectId.value = "A";
  State.form.project_dir = "/projects/A";
  Actions.saveLastJobConfig();
  filterProjectId.value = "B";
  State.form.project_dir = "/projects/B";
  await Actions.applyLastJobConfig();
  expect(State.form.project_id).toBe("B");
  expect(State.form.project_dir).toBe("/projects/B");
  expect(State.jobMsgOk.value).toBe(false);
  expect(State.jobMsg.value).toContain("项目 A");
});

it("identifies a registered offline device and allows cancelling before submission", async () => {
  enterSession("operator");
  Object.assign(State.form, { project_id: "P", device_udids: "known", project_dir: "dir", platform: "android" });
  const device = { udid: "known", platform: "android", state: "offline", runner_id: "node", model: "", name: "" };
  const request = vi.spyOn(Api, "api").mockResolvedValue({ items: [device], total: 1, page: 1, page_size: 50 });
  const submitting = Actions.onCreateJob(new Event("submit"));
  await vi.waitFor(() => expect(notifyConfirm.value?.text).toContain("已登记设备 known 当前离线"));
  notifyConfirm.value?.resolve(false);
  await submitting;
  expect(request).toHaveBeenCalledOnce();
});

it("resolves manually entered devices against the project and rejects an unknown UDID before creation", async () => {
  enterSession("operator");
  Object.assign(State.form, { project_id: "P", device_udids: "unknown", project_dir: "dir", platform: "android" });
  const request = vi.spyOn(Api, "api").mockResolvedValue({ items: [], total: 0, page: 1, page_size: 50 });
  await Actions.onCreateJob(new Event("submit"));
  expect(request).toHaveBeenCalledOnce();
  const query = new URL(request.mock.calls[0][0], "https://example.test").searchParams;
  expect(query.get("project_id")).toBe("P");
  expect(query.get("q")).toBe("unknown");
  expect(State.jobMsg.value).toContain("当前项目无法选用设备 unknown");
  expect(notifyConfirm.value).toBeNull();
});

it("clears the password when applying a session and on logout", async () => {
  loginForm.password = "fixture-password";
  await applyAuthSession("test-login", { id: "operator", username: "operator", role: "operator" });
  expect(loginForm.password).toBe("");
  loginForm.password = "new-fixture-password";
  Api.clearSession();
  expect(loginForm.password).toBe("");
});

it("discards a comparison after the selected job changes", async () => {
  enterSession("operator");
  const pending = deferred<unknown>();
  const request = vi.spyOn(Api, "api").mockImplementation(() => pending.promise as never);
  Object.assign(State.compareForm, { left: "job-1", right: "job-2" });
  const comparing = Actions.onCompareReports(new Event("submit"));
  State.compareForm.right = "job-3";
  pending.resolve({ verdict: "same" });
  await comparing;
  expect(request.mock.calls[0][1]?.signal?.aborted).toBe(true);
  expect(State.compareResult.value).toBeNull();
});

it("discards a report preview after changing workspace", async () => {
  enterSession("operator");
  const pending = deferred<Response>();
  const request = vi.spyOn(Api, "sessionFetch").mockImplementation(() => pending.promise);
  const loading = Actions.onViewReport("job-1");
  State.logJobId.value = "job-1";
  filterOrgId.value = "new-workspace";
  pending.resolve(new Response("report"));
  await loading;
  expect(request.mock.calls[0][1]?.signal?.aborted).toBe(true);
  expect(State.reportView.value).toBeNull();
  expect(State.logJobId.value).toBeNull();
});

it("discards stale Runner provisioning feedback after a session ends", async () => {
  enterSession("first-user");
  const pending = deferred<unknown>();
  const request = vi.spyOn(Api, "api").mockImplementation(() => pending.promise as never);
  const issuing = Actions.onIssueRunnerToken("test-runner");
  expect(notifyConfirm.value).not.toBeNull();
  notifyConfirm.value?.resolve(true);
  await vi.waitFor(() => expect(request).toHaveBeenCalledOnce());

  Api.clearSession();
  enterSession("second-user");
  pending.resolve({ runner_id: "test-runner", api_token: "placeholder" });
  await issuing;
  expect(notifyCopy.value).toBeNull();
});

it("restores templates and prior runs only to the account that saved them", async () => {
  localStorage.setItem("ap.mc.job.templates.v1", JSON.stringify([{ name: "legacy" }]));
  enterSession("first-user");
  expect(State.jobTemplates.value).toEqual([]);
  State.form.project_dir = "first-workspace";
  State.form.webhook_url = "https://example.test/first";
  Actions.saveLastJobConfig();
  const saving = Actions.saveJobAsTemplate();
  notifyPrompt.value?.resolve("First template");
  await saving;

  Api.clearSession();
  enterSession("second-user");
  expect(State.form.project_dir).toBe("");
  expect(State.form.webhook_url).toBe("");
  expect(State.lastJobConfig.value).toBeNull();
  expect(State.jobTemplates.value).toEqual([]);
  State.form.project_dir = "second-workspace";
  Actions.saveLastJobConfig();

  Api.clearSession();
  enterSession("first-user");
  expect(State.form.project_dir).toBe("");
  expect(State.lastJobConfig.value?.project_dir).toBe("first-workspace");
  expect(State.jobTemplates.value.map(({ name }) => name)).toEqual(["First template"]);
  await Actions.applyLastJobConfig();
  expect(State.form.project_dir).toBe("first-workspace");
});

it.each([
  ["job", State.form, State.artifactEntries, State.artifactEntriesLoading],
  ["schedule", State.scheduleForm, State.scheduleArtifactEntries, State.scheduleArtifactEntriesLoading],
] as const)("keeps %s entry paths empty after clearing the artifact", async (_kind, form, entries, loading) => {
  enterSession("operator");
  const pending = deferred<unknown>();
  const request = vi.spyOn(Api, "api").mockImplementation(() => pending.promise as never);
  form.artifact_id = "old-artifact";
  await nextTick();
  expect(request).toHaveBeenCalledOnce();
  expect(loading.value).toBe(true);
  form.artifact_id = "";
  await nextTick();
  pending.resolve([{ name: "Old entry", path: "old.yml", kind: "case" }]);
  await pending.promise;
  await nextTick();
  expect(entries.value).toEqual([]);
  expect(form.entry_paths).toEqual([]);
  expect(loading.value).toBe(false);
});

it("preserves last-good runners, devices, and managed runner data on transient poll errors (FE-M7)", async () => {
  enterSession("operator");
  const goodRunner = { runner_id: "r-1", online: true } as Api.Runner;
  const goodDevice = { id: "d-1", udid: "U-1", platform: "android", runner_id: "r-1", state: "online" } as Api.Device;
  const goodBoard = {
    summary: { online: 1, busy: 0, free: 1, by_platform: {}, by_runner: {} },
  };
  const goodManaged = { enabled: true, running: true, runner_id: "managed-local" } as Api.ManagedRunnerStatus;

  State.runners.value = [goodRunner];
  State.devices.value = [goodDevice];
  State.dispatchDevices.value = [goodDevice];
  State.deviceBoard.value = goodBoard;
  State.managedRunner.value = goodManaged;

  vi.spyOn(Api, "api").mockRejectedValue(new Error("network timeout"));

  await Actions.refreshRunners();
  expect(State.runners.value).toEqual([goodRunner]);
  expect(State.runnersRefreshError.value).toContain("network timeout");

  await Actions.refreshDevicesData();
  expect(State.devices.value).toEqual([goodDevice]);
  expect(State.dispatchDevices.value).toEqual([goodDevice]);
  expect(State.deviceBoard.value).toEqual(goodBoard);
  expect(State.devicesRefreshError.value).toContain("network timeout");

  await Actions.refreshManagedRunner();
  expect(State.managedRunner.value).toEqual(goodManaged);
  expect(State.managedRunnerRefreshError.value).toContain("network timeout");
});
