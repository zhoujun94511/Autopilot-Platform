import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { nextTick } from "vue";
import { flushPromises, mount } from "@vue/test-utils";
import * as remoteApi from "../../api/remote";
import type { Device } from "../../api";
import { remoteDialogState, type RemoteSessionInfo } from "../../composables/useRemoteSession";
import RemoteDeviceLogPanel from "./RemoteDeviceLogPanel.vue";

class MockRemoteEventSource {
  static instances: MockRemoteEventSource[] = [];

  onopen: (() => void) | null = null;
  onmessage: ((ev: MessageEvent) => void) | null = null;
  onerror: (() => void) | null = null;
  close = vi.fn();

  constructor(public url: string) {
    MockRemoteEventSource.instances.push(this);
  }

  emitOpen() {
    this.onopen?.();
  }

  emitLine(line: string) {
    this.onmessage?.(new MessageEvent("message", { data: line }));
  }
}

describe("RemoteDeviceLogPanel", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    MockRemoteEventSource.instances = [];
    vi.stubGlobal("EventSource", MockRemoteEventSource);
    remoteDialogState.value = {
      mode: "controller",
      device: { id: "dev-android-01" } as Device,
      session: { id: "sess-log-01", device_id: "dev-android-01" } as RemoteSessionInfo,
      resolve: vi.fn(),
    };
    vi.spyOn(remoteApi, "apiCreateDeviceLogStreamToken").mockResolvedValue({
      access_token: "remote-log-token",
      expires_in: 120,
      token_type: "bearer",
    });
  });

  afterEach(() => {
    remoteDialogState.value = null;
    localStorage.clear();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
    vi.useRealTimers();
  });

  it("virtualizes hundreds of device log lines and narrows visible lines with text filter", async () => {
    const wrapper = mount(RemoteDeviceLogPanel, {
      props: { platform: "android" },
    });

    await flushPromises();
    await nextTick();

    expect(MockRemoteEventSource.instances).toHaveLength(1);
    const source = MockRemoteEventSource.instances[0];
    source.emitOpen();

    const totalLines = 400;
    const matchIndices = new Set([10, 75, 180, 260, 395]);
    for (let i = 1; i <= totalLines; i += 1) {
      const marker = matchIndices.has(i) ? "CRITICAL_TIMEOUT" : "routine heartbeat";
      source.emitLine(`12-29 08:00:00.000  1000  1001 I ActivityManager: [line-${i}] ${marker}`);
    }

    // Advance past the 80ms batch flush interval in useRemoteDeviceLogs.
    await vi.advanceTimersByTimeAsync(120);
    await nextTick();

    expect(wrapper.get(".remote-log-counter").text()).toBe("400 / 400");

    // Virtualization should render only a bounded DOM window, far fewer than 400 rows.
    const initialDomRows = wrapper.findAll(".remote-log-line");
    expect(initialDomRows.length).toBeGreaterThan(0);
    expect(initialDomRows.length).toBeLessThan(100);
    expect(initialDomRows.some((row) => row.text().includes("[line-400]"))).toBe(true);

    // Apply content text filter and verify only matching rows remain.
    const filterInput = wrapper.get('input[placeholder="子串过滤（仅本页）"]');
    await filterInput.setValue("CRITICAL_TIMEOUT");
    await nextTick();

    expect(wrapper.get(".remote-log-counter").text()).toBe("5 / 400");
    const filteredRows = wrapper.findAll(".remote-log-line");
    expect(filteredRows).toHaveLength(5);
    for (const row of filteredRows) {
      expect(row.text()).toContain("CRITICAL_TIMEOUT");
    }

    // Non-matching filter shows the empty-match state cleanly.
    await filterInput.setValue("NO_SUCH_TOKEN_XYZ");
    await nextTick();

    expect(wrapper.get(".remote-log-counter").text()).toBe("0 / 400");
    expect(wrapper.findAll(".remote-log-line")).toHaveLength(0);
    expect(wrapper.get(".remote-log-empty").text()).toContain("无匹配日志");

    // Clearing the filter restores the full virtualized slice.
    await filterInput.setValue("");
    await nextTick();

    expect(wrapper.get(".remote-log-counter").text()).toBe("400 / 400");
    const restoredRows = wrapper.findAll(".remote-log-line");
    expect(restoredRows.length).toBeGreaterThan(0);
    expect(restoredRows.length).toBeLessThan(100);

    wrapper.unmount();
    expect(source.close).toHaveBeenCalled();
  });
});
