import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { nextTick } from "vue";
import { flushPromises, mount } from "@vue/test-utils";
import * as api from "../api";
import JobLogViewer from "./JobLogViewer.vue";

class MockEventSource {
  static readonly CONNECTING = 0;
  static readonly OPEN = 1;
  static readonly CLOSED = 2;
  static instances: MockEventSource[] = [];

  readyState = MockEventSource.OPEN;
  onopen: ((ev: Event) => void) | null = null;
  onmessage: ((ev: MessageEvent) => void) | null = null;
  onerror: ((ev: Event) => void) | null = null;
  listeners = new Map<string, Array<(ev: Event) => void>>();
  close = vi.fn(() => {
    this.readyState = MockEventSource.CLOSED;
  });

  constructor(public url: string) {
    MockEventSource.instances.push(this);
  }

  addEventListener(type: string, listener: (ev: Event) => void) {
    const list = this.listeners.get(type) ?? [];
    list.push(listener);
    this.listeners.set(type, list);
  }

  emitOpen() {
    this.onopen?.(new Event("open"));
  }

  emitMessage(payload: { start?: number; offset: number; text: string }) {
    this.onmessage?.(new MessageEvent("message", { data: JSON.stringify(payload) }));
  }
}

function buildLogPayload(lineCount: number): string {
  return Array.from({ length: lineCount }, (_, i) => `2026-12-29T08:00:00Z [INFO] job-line-${i + 1}`).join("\n");
}

describe("JobLogViewer", () => {
  beforeEach(() => {
    MockEventSource.instances = [];
    vi.stubGlobal("EventSource", MockEventSource);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("virtualizes a 2,000-line job log while preserving content and controls", async () => {
    const totalLines = 2_000;
    const initialLog = buildLogPayload(totalLines);
    const initialBytes = new TextEncoder().encode(initialLog).length;

    vi.spyOn(api, "sessionFetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("/stream-token")) {
        return new Response(JSON.stringify({ access_token: "tok-123" }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      return new Response(initialLog, {
        status: 200,
        headers: { "X-MC-Log-Bytes": String(initialBytes) },
      });
    });

    const wrapper = mount(JobLogViewer, {
      props: { jobId: "job-1234567890abcdef" },
      global: {
        stubs: {
          ApModal: { template: "<div><slot /><slot name='actions' /></div>" },
        },
      },
    });

    await flushPromises();
    await nextTick();

    // Virtual windowing should render only a small DOM slice instead of all 2,000 lines.
    const renderedLines = wrapper.findAll(".log-viewer-line");
    expect(renderedLines.length).toBeGreaterThan(0);
    expect(renderedLines.length).toBeLessThan(120);

    // Initial auto-follow scrolls to bottom so the final log line is visible.
    const tailTexts = renderedLines.map((node) => node.text());
    expect(tailTexts.some((t) => t.includes("job-line-2000"))).toBe(true);
    expect(tailTexts.some((t) => t.includes("job-line-1\n") || t.endsWith("job-line-1"))).toBe(false);

    // Top spacer accounts for skipped lines above the viewport.
    const spacers = wrapper.findAll(".log-viewer-spacer");
    expect(spacers.length).toBeGreaterThan(0);

    // Scroll to the top of the virtualized viewport and verify line 1 renders.
    const body = wrapper.get(".log-viewer-body").element as HTMLElement;
    Object.defineProperty(body, "clientHeight", { configurable: true, value: 560 });
    Object.defineProperty(body, "scrollHeight", { configurable: true, value: totalLines * 20 });
    body.scrollTop = 0;
    await wrapper.get(".log-viewer-body").trigger("scroll");
    await nextTick();

    const topLines = wrapper.findAll(".log-viewer-line");
    expect(topLines.length).toBeGreaterThan(0);
    expect(topLines.length).toBeLessThan(120);
    expect(topLines[0].text()).toContain("job-line-1");

    // Scrolling away from bottom pauses follow mode and switches the button label.
    const followBtn = wrapper.findAll("button").find((b) => b.text().includes("跟随"));
    expect(followBtn).toBeDefined();
    expect(followBtn!.text()).toBe("跟随最新日志");
    expect(followBtn!.attributes("aria-pressed")).toBe("false");

    // Incoming SSE log chunk while paused shows the "有新日志" indicator.
    expect(MockEventSource.instances).toHaveLength(1);
    const source = MockEventSource.instances[0];
    source.emitOpen();
    const extraChunk = "\n2026-12-29T08:05:00Z [INFO] job-line-2001";
    const extraBytes = new TextEncoder().encode(extraChunk).length;
    source.emitMessage({
      start: initialBytes,
      offset: initialBytes + extraBytes,
      text: extraChunk,
    });
    await nextTick();

    expect(wrapper.find(".log-new").exists()).toBe(true);
    expect(wrapper.find(".log-new").text()).toContain("有新日志");

    // Clicking "跟随最新日志" resumes following, clears indicator, and jumps to bottom.
    await followBtn!.trigger("click");
    await nextTick();

    expect(followBtn!.text()).toBe("暂停跟随");
    expect(followBtn!.attributes("aria-pressed")).toBe("true");
    expect(wrapper.find(".log-new").exists()).toBe(false);
    expect(wrapper.findAll(".log-viewer-line").some((n) => n.text().includes("job-line-2001"))).toBe(true);

    // Clicking "关闭" emits close event.
    const closeBtn = wrapper.findAll("button").find((b) => b.text() === "关闭");
    expect(closeBtn).toBeDefined();
    await closeBtn!.trigger("click");
    expect(wrapper.emitted("close")).toHaveLength(1);

    wrapper.unmount();
    expect(source.close).toHaveBeenCalled();
  });
});
