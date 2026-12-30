import { defineComponent } from "vue";
import { flushPromises, mount } from "@vue/test-utils";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import type { Device } from "../api";
import * as remoteApi from "../api/remote";
import { closeRemoteDialog, openRemoteDialog } from "../composables/useRemoteSession";
import * as transport from "../composables/remote/useRemoteTransport";
import RemoteDeviceDialog from "./RemoteDeviceDialog.vue";

vi.mock("../api/bootstrap", () => ({ loadPlatformBootstrap: vi.fn() }));
vi.mock("../composables/mcPolling", () => ({ setOverlayBusy: vi.fn() }));

const stage = defineComponent({
  name: "RemoteStage",
  emits: ["hevcFallback"],
  methods: { clearMediaStream() {}, clearMjpegFrame() {}, closeHevc() {} },
  template: "<div />",
});

const session = {
  id: "session", device_id: "device", runner_id: "runner", platform: "android",
  status: "ready", capabilities: ["webrtc"], participant_role: "controller",
} satisfies remoteApi.RemoteSessionApiOut;
const send = vi.fn(() => true);
const closeTransport = vi.fn();
let handlers: transport.RemoteTransportHandlers;
let wrapper: ReturnType<typeof mount>;

beforeEach(() => {
  vi.useFakeTimers();
  vi.stubGlobal("RTCPeerConnection", class {
    addTransceiver() {}
    createDataChannel() { return { addEventListener() {} }; }
    async createOffer() { return { type: "offer", sdp: "offer" }; }
    async setLocalDescription() {}
    close() {}
  });
  vi.spyOn(transport, "connectRemoteTransport").mockImplementation((_session, callbacks) => {
    handlers = callbacks;
    return { send, close: closeTransport, mode: "ws" };
  });
  vi.spyOn(remoteApi, "apiCreateRemoteSession").mockResolvedValue(session);
  vi.spyOn(remoteApi, "apiGetRemoteSession").mockResolvedValue(session);
  vi.spyOn(remoteApi, "apiPollRemoteMedia").mockResolvedValue({ session_status: "ready" });
  vi.spyOn(remoteApi, "apiPollRemoteSignaling").mockResolvedValue({ session_status: "ready" });
  wrapper = mount(RemoteDeviceDialog, {
    global: { stubs: {
      ApModal: { template: "<div><slot/><slot name='actions'/></div>" },
      RemoteStage: stage, RemoteSideDrawer: true, RemoteToolbar: true,
    } },
  });
});

afterEach(() => {
  closeRemoteDialog();
  wrapper.unmount();
  vi.restoreAllMocks();
  vi.clearAllMocks();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

it("keeps the Runner remedy visible when HTTP signaling sees failed before the status poll", async () => {
  void openRemoteDialog({ id: "device", platform: "android" } as Device);
  await flushPromises();
  vi.mocked(remoteApi.apiPollRemoteSignaling).mockResolvedValue({ session_status: "failed" });
  vi.mocked(remoteApi.apiGetRemoteSession).mockResolvedValue({
    ...session, status: "failed", error_message: "webrtc: aiortc not installed; install requirements-webrtc.txt",
  });
  await vi.advanceTimersByTimeAsync(1_500);
  expect(wrapper.get('[role="alert"]').text()).toContain('python -m pip install -e ".[runner_remote]"');
  expect(wrapper.text()).not.toContain("requirements-webrtc");
  expect(closeTransport).toHaveBeenCalledOnce();
  await vi.advanceTimersByTimeAsync(30_000);
  expect(wrapper.get('[role="status"]').text()).toBe("远控会话失败");
  expect(remoteApi.apiGetRemoteSession).toHaveBeenCalledTimes(2);
});

it("renders a failed WebSocket session without exposing Runner exception details", async () => {
  void openRemoteDialog({ id: "device", platform: "android" } as Device);
  await flushPromises();
  await handlers.onMessage({
    channel: "event", name: "session.closed",
    payload: { status: "failed", reason: "webrtc: aiortc unavailable: private diagnostic" },
  });
  expect(wrapper.get('[role="alert"]').text()).toContain("aiortc");
  expect(wrapper.text()).not.toContain("private diagnostic");
  expect(closeTransport).toHaveBeenCalledOnce();
});

it("requests MJPEG after HEVC fallback without reporting a session failure", async () => {
  vi.stubGlobal("VideoDecoder", { isConfigSupported: async () => ({ supported: true }) });
  vi.mocked(remoteApi.apiCreateRemoteSession).mockResolvedValue({
    ...session, platform: "ios", capabilities: ["mjpeg", "ios-wda"],
  });
  void openRemoteDialog({ id: "device", platform: "ios" } as Device);
  await flushPromises();
  wrapper.getComponent(stage).vm.$emit("hevcFallback", "浏览器无法解码 HEVC");
  await flushPromises();
  expect(send).toHaveBeenCalledWith(expect.objectContaining({
    payload: { t: "stream.configure", provider: "mjpeg" },
  }));
  expect(wrapper.find('[role="alert"]').exists()).toBe(false);
  expect(closeTransport).not.toHaveBeenCalled();
});

it("tears down on non-persisted pagehide but does not kill the session on beforeunload", async () => {
  void openRemoteDialog({ id: "device", platform: "android" } as Device);
  await flushPromises();
  expect(closeTransport).not.toHaveBeenCalled();

  window.dispatchEvent(new Event("beforeunload"));
  await flushPromises();
  expect(closeTransport).not.toHaveBeenCalled();

  const persistedHide = new Event("pagehide") as PageTransitionEvent;
  Object.defineProperty(persistedHide, "persisted", { value: true });
  window.dispatchEvent(persistedHide);
  await flushPromises();
  expect(closeTransport).not.toHaveBeenCalled();

  const finalHide = new Event("pagehide") as PageTransitionEvent;
  Object.defineProperty(finalHide, "persisted", { value: false });
  window.dispatchEvent(finalHide);
  await flushPromises();
  expect(closeTransport).toHaveBeenCalledOnce();
});
