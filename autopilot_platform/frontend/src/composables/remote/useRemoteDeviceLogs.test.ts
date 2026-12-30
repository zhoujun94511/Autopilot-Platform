import { afterEach, expect, it, vi } from "vitest";
import { createApp, nextTick, type App } from "vue";
import * as remoteApi from "../../api/remote";
import { remoteDialogState, type RemoteSessionInfo } from "../useRemoteSession";
import type { Device } from "../../api";
import { useRemoteDeviceLogs } from "./useRemoteDeviceLogs";

let app: App | undefined;

afterEach(() => {
  app?.unmount();
  app = undefined;
  remoteDialogState.value = null;
  localStorage.clear();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  vi.useRealTimers();
});

it("stops retrying after four failed reconnects following a previously stable stream", async () => {
  vi.useFakeTimers();
  const sources: FakeEventSource[] = [];
  class FakeEventSource {
    onopen?: () => void;
    onerror?: () => void;
    close = vi.fn();
    constructor() {
      sources.push(this);
    }
  }
  vi.stubGlobal("EventSource", FakeEventSource);
  remoteDialogState.value = {
    mode: "controller",
    device: { id: "device" } as Device,
    session: { id: "log-fixture" } as RemoteSessionInfo,
    resolve: vi.fn(),
  };
  vi.spyOn(remoteApi, "apiCreateDeviceLogStreamToken").mockResolvedValue({
    access_token: "mock",
    expires_in: 120,
    token_type: "bearer",
  });
  let logs!: ReturnType<typeof useRemoteDeviceLogs>;
  app = createApp({ setup: () => {
    logs = useRemoteDeviceLogs("android");
    return () => null;
  } });
  app.mount(document.createElement("div"));
  await nextTick();
  sources[0].onopen?.();
  await vi.advanceTimersByTimeAsync(16_000);
  sources[0].onerror?.();

  for (let attempt = 1; attempt <= 4; attempt += 1) {
    await vi.advanceTimersByTimeAsync(2_000);
    sources[attempt].onerror?.();
  }
  await vi.advanceTimersByTimeAsync(4_000);
  expect(sources).toHaveLength(5);
  expect(logs.status.value).toBe("已暂停");
});

it("opens one log connection when multiple log filters are pending and closes it on disposal", async () => {
  class LogSource {
    static connections: LogSource[] = [];
    close = vi.fn();
    constructor(public url: string) {
      LogSource.connections.push(this);
    }
  }
  vi.stubGlobal("EventSource", LogSource);
  remoteDialogState.value = {
    mode: "controller",
    device: { id: "device" } as Device,
    session: { id: "log-fixture" } as RemoteSessionInfo,
    resolve: vi.fn(),
  };
  type LogToken = Awaited<ReturnType<typeof remoteApi.apiCreateDeviceLogStreamToken>>;
  const token = (access_token: string) => ({ access_token } as LogToken);
  let resolveOld!: (value: LogToken) => void;
  let resolveNew!: (value: LogToken) => void;
  const request = vi.spyOn(remoteApi, "apiCreateDeviceLogStreamToken")
    .mockResolvedValueOnce(token("initial"))
    .mockImplementationOnce(() => new Promise((resolve) => { resolveOld = resolve; }))
    .mockImplementationOnce(() => new Promise((resolve) => { resolveNew = resolve; }));
  let logs!: ReturnType<typeof useRemoteDeviceLogs>;
  app = createApp({ setup: () => {
    logs = useRemoteDeviceLogs("android");
    return () => null;
  } });
  app.mount(document.createElement("div"));

  await vi.waitFor(() => expect(logs.streaming.value).toBe(true));
  logs.tag.value = "old";
  await nextTick();
  logs.tag.value = "current";
  await nextTick();
  expect(request).toHaveBeenCalledTimes(3);
  resolveNew(token("current"));
  await nextTick();
  resolveOld(token("old"));
  await nextTick();

  expect(LogSource.connections).toHaveLength(2);
  const [initial, current] = LogSource.connections;
  expect(initial.close).toHaveBeenCalledOnce();
  expect(current.url).toContain("tag=current");
  app.unmount();
  app = undefined;
  expect(current.close).toHaveBeenCalledOnce();
});

it("clears buffered logs on session switch, guards unsafe regexes, and defers blob URL revocation", async () => {
  vi.useFakeTimers();
  const sources: Array<{ onmessage?: (ev: { data: string }) => void; close: ReturnType<typeof vi.fn> }> = [];
  class FakeEventSource {
    onmessage?: (ev: { data: string }) => void;
    close = vi.fn();
    constructor() {
      sources.push(this);
    }
  }
  vi.stubGlobal("EventSource", FakeEventSource);
  const createUrl = vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:log-test");
  const revokeUrl = vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => {});
  vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});

  remoteDialogState.value = {
    mode: "controller",
    device: { id: "device-1" } as Device,
    session: { id: "session-1" } as RemoteSessionInfo,
    resolve: vi.fn(),
  };
  vi.spyOn(remoteApi, "apiCreateDeviceLogStreamToken").mockResolvedValue({
    access_token: "tok",
    expires_in: 120,
    token_type: "bearer",
  });

  let logs!: ReturnType<typeof useRemoteDeviceLogs>;
  app = createApp({ setup: () => {
    logs = useRemoteDeviceLogs("ios");
    return () => null;
  } });
  app.mount(document.createElement("div"));
  await vi.waitFor(() => expect(sources).toHaveLength(1));

  sources[0].onmessage?.({ data: "<Info> May 1 10:00:00 host SpringBoard[10]: hello world" });
  await vi.advanceTimersByTimeAsync(100);
  expect(logs.totalCount.value).toBe(1);

  // Safe regex checks: invalid syntax, >200 chars, nested quantifier ReDoS
  logs.regexOn.value = true;
  logs.grep.value = "[unclosed";
  expect(logs.searchErr.value).toBe(true);
  expect(logs.visibleLines.value).toEqual([]);

  logs.grep.value = "a".repeat(201);
  expect(logs.searchErr.value).toBe(true);

  logs.grep.value = "(a+)+";
  expect(logs.searchErr.value).toBe(true);

  logs.grep.value = "SpringBoard";
  expect(logs.searchErr.value).toBe(false);
  expect(logs.visibleLines.value).toHaveLength(1);

  // Deferred URL.revokeObjectURL on save()
  logs.save();
  expect(createUrl).toHaveBeenCalledOnce();
  expect(revokeUrl).not.toHaveBeenCalled();
  await vi.advanceTimersByTimeAsync(1_000);
  expect(revokeUrl).toHaveBeenCalledExactlyOnceWith("blob:log-test");

  // Switching session clears previous log buffer
  remoteDialogState.value = {
    mode: "controller",
    device: { id: "device-2" } as Device,
    session: { id: "session-2" } as RemoteSessionInfo,
    resolve: vi.fn(),
  };
  await nextTick();
  expect(logs.totalCount.value).toBe(0);
  expect(logs.visibleLines.value).toEqual([]);
});
