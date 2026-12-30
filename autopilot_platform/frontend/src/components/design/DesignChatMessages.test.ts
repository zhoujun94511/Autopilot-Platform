import { afterEach, describe, expect, it, vi } from "vitest";
import { nextTick } from "vue";
import { mount } from "@vue/test-utils";
import * as ChatDisplay from "../../utils/chatMessageDisplay";
import DesignChatMessages from "./DesignChatMessages.vue";
import type { ChatMessage } from "../../api/designChat";

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

function makeMsg(id: string, content: string, role: "user" | "assistant" = "assistant"): ChatMessage {
  return {
    id,
    session_id: "s-1",
    role,
    content,
    created_at: "2026-01-01T00:00:00Z",
  };
}

describe("DesignChatMessages (FE-M6)", () => {
  it("memoizes historical message markdown and coalesces streamingText updates via rAF", async () => {
    const rafQueue: Array<{ id: number; cb: FrameRequestCallback }> = [];
    let nextRafId = 1;
    const cancelSpy = vi.fn((id: number) => {
      const idx = rafQueue.findIndex((item) => item.id === id);
      if (idx >= 0) rafQueue.splice(idx, 1);
    });
    vi.stubGlobal("requestAnimationFrame", (cb: FrameRequestCallback) => {
      const id = nextRafId++;
      rafQueue.push({ id, cb });
      return id;
    });
    vi.stubGlobal("cancelAnimationFrame", cancelSpy);

    const renderSpy = vi.spyOn(ChatDisplay, "renderChatBody");

    const wrapper = mount(DesignChatMessages, {
      props: {
        messages: [makeMsg("m-1", "**hello**"), makeMsg("m-2", "`code`", "user")],
        streamingText: "",
        streamMode: "token",
        generalMode: true,
        activeSessionId: "",
        projectReady: false,
        starters: [],
        canPickStarter: true,
      },
    });

    // Initial render parses the 2 committed messages once each
    expect(renderSpy).toHaveBeenCalledTimes(2);
    renderSpy.mockClear();

    // Rapid streaming chunks within one animation frame
    await wrapper.setProps({ streamingText: "chunk1" });
    await wrapper.setProps({ streamingText: "chunk1 chunk2" });
    await wrapper.setProps({ streamingText: "chunk1 chunk2 **chunk3**" });

    // Historical messages were NOT re-parsed, and streamingText waits for rAF
    expect(renderSpy).toHaveBeenCalledTimes(0);
    expect(rafQueue.length).toBe(1);

    // Flush the animation frame: only the latest streamingText is parsed once
    const frame = rafQueue.shift()!;
    frame.cb(16);
    await nextTick();

    expect(renderSpy).toHaveBeenCalledTimes(1);
    expect(renderSpy).toHaveBeenCalledWith("chunk1 chunk2 **chunk3**", "assistant");
    expect(wrapper.find(".msg-bubble.streaming .bubble-body").html()).toContain(
      "<strong>chunk3</strong>",
    );

    // Clearing streamingText flushes immediately without waiting for rAF
    await wrapper.setProps({ streamingText: "" });
    expect(wrapper.find(".msg-bubble.streaming").exists()).toBe(false);

    // Pending rAF is cancelled on unmount
    await wrapper.setProps({ streamingText: "pending-unmount" });
    expect(rafQueue.length).toBe(1);
    const pendingId = rafQueue[0].id;
    wrapper.unmount();
    expect(cancelSpy).toHaveBeenCalledWith(pendingId);
  });

  it("coalesces scrollToBottom via rAF and flushes immediately when requested", () => {
    const rafQueue: Array<{ id: number; cb: FrameRequestCallback }> = [];
    let nextRafId = 1;
    vi.stubGlobal("requestAnimationFrame", (cb: FrameRequestCallback) => {
      const id = nextRafId++;
      rafQueue.push({ id, cb });
      return id;
    });
    vi.stubGlobal("cancelAnimationFrame", (id: number) => {
      const idx = rafQueue.findIndex((item) => item.id === id);
      if (idx >= 0) rafQueue.splice(idx, 1);
    });

    const wrapper = mount(DesignChatMessages, {
      props: {
        messages: [makeMsg("m-1", "hi")],
        streamingText: "",
        streamMode: "",
        generalMode: true,
        activeSessionId: "",
        projectReady: false,
        starters: [],
        canPickStarter: true,
      },
    });

    const vm = wrapper.vm as unknown as {
      rootEl: HTMLElement | null;
      scrollToBottom: (immediate?: boolean) => void;
    };
    const el = vm.rootEl!;
    Object.defineProperty(el, "scrollHeight", { value: 420, configurable: true });
    el.scrollTop = 0;

    vm.scrollToBottom(false);
    vm.scrollToBottom(false);
    vm.scrollToBottom(false);
    expect(rafQueue.length).toBe(1);
    expect(el.scrollTop).toBe(0);

    rafQueue.shift()!.cb(16);
    expect(el.scrollTop).toBe(420);

    // Immediate flush sets scrollTop synchronously
    Object.defineProperty(el, "scrollHeight", { value: 900, configurable: true });
    vm.scrollToBottom(true);
    expect(el.scrollTop).toBe(900);
    wrapper.unmount();
  });
});
