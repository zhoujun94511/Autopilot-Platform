<script setup lang="ts">
/**
 * Platform Web 远控面板：Android WebRTC / iOS 27 HEVC 或 WDA MJPEG + 触控。
 * DataChannel 对齐 WebAppFlaskscrcpy：Runner 创建 input，浏览器 ondatachannel 接收。
 */
import { computed, nextTick, onBeforeUnmount, onMounted, ref, shallowRef, watch } from "vue";
import ApModal from "./ApModal.vue";
import RemoteSideDrawer from "./remote/RemoteSideDrawer.vue";
import RemoteStage from "./remote/RemoteStage.vue";
import RemoteToolbar from "./remote/RemoteToolbar.vue";
import {
  closeRemoteSession,
  createRemoteSession,
  getRemoteSession,
  joinRemoteSession,
  pollMedia,
  prefersMjpeg,
  remoteDialogState,
  type RemoteSessionInfo,
} from "../composables/useRemoteSession";
import { loadPlatformBootstrap } from "../api/bootstrap";
import { displayName } from "../utils/deviceDisplay";
import { notify } from "../composables/useNotify";
import {
  connectRemoteTransport,
  type RemoteTransport,
} from "../composables/remote/useRemoteTransport";
import {
  configureRemoteCommandSender,
  emitRemoteCommandMessage,
  setRemoteStreamControlReady,
  VIEWER_READONLY_COMMANDS,
  type RemoteCommandMessage,
} from "../composables/remote/useRemoteCommands";
import {
  jpegB64ToBytes,
  unpackBinaryFrame,
} from "../composables/remote/jpegBinaryFrame";
import { browserSupportsHevc } from "../composables/remote/hevcPlayback";
import {
  markRemoteCold,
  markRunnerConnectedOnce,
  resetRemoteColdTrace,
} from "../composables/remote/remoteColdTrace";
import { useRemoteWebRtc } from "../composables/remote/useRemoteWebRtc";
import { useRemoteInputActions } from "../composables/remote/useRemoteInputActions";
import { apiLeaveRemoteParticipant, apiPostRemoteCommand } from "../api/remote";
import { api, ApiHttpError, getAuthSessionVersion, loadJwt } from "../api";
import { setOverlayBusy } from "../composables/mcPolling";

const statusText = ref("准备中…");
const errorText = ref("");
const stageEl = ref<InstanceType<typeof RemoteStage> | null>(null);
const connecting = ref(false);
const useMjpeg = ref(false);
const frameUrl = ref("");
const transportMode = ref("http");
/** 须为 ref：pc 为普通变量，computed 无法追踪 connectionState。 */
const webrtcConnected = ref(false);
const inputReady = ref(false);
const videoWidth = ref(1080);
const videoHeight = ref(1920);

let pollTimer: number | null = null;
let statusTimer: number | null = null;
let transport: RemoteTransport | null = null;
let sessionId = "";
const activeSession = shallowRef<RemoteSessionInfo | null>(null);
const participantRole = ref<"controller" | "viewer" | null>(null);
let pendingMjpeg: { bytes: Uint8Array; mime: string } | null = null;
let mjpegPaintScheduled = false;
let mjpegRafId: number | null = null;
let mjpegConnectedHint = false;
let hevcGaveUp = false;
let hevcDecoderUnsupported = false;
let hevcSupportPromise: Promise<boolean> | null = null;
let sessionGen = 0;
let pollInFlight = false;
let statusInFlight = false;

type PictureWait = "webrtc" | "hevc" | "mjpeg";

const PRE_READY_STATUS = new Set([
  "等待 Runner 就绪并协商 WebRTC…",
  "创建远控会话…",
  "加入旁观会话…",
  "等待 Runner 准备画面…",
  "等待 Runner 准备 WDA/MJPEG…",
  "等待 Runner 准备 WDA/HEVC…",
  "WebSocket 已连接，等待 WDA/MJPEG…",
  "WebSocket 已连接，等待 WDA/HEVC…",
  "WebSocket 已连接，协商 WebRTC…",
  "正在连接 WebSocket…",
]);

function sessionPlatform(): string {
  return String(remoteDialogState.value?.session?.platform || "").toLowerCase();
}

function hevcSupport(): Promise<boolean> {
  if (!hevcSupportPromise) hevcSupportPromise = browserSupportsHevc();
  return hevcSupportPromise;
}

async function resolveIosPicture(): Promise<"hevc" | "mjpeg"> {
  if (sessionPlatform() !== "ios" || hevcGaveUp) return "mjpeg";
  const ok = await hevcSupport();
  return !hevcGaveUp && ok ? "hevc" : "mjpeg";
}

function wsConnectedText(picture: PictureWait): string {
  if (picture === "webrtc") return "WebSocket 已连接，协商 WebRTC…";
  if (picture === "hevc") return "WebSocket 已连接，等待 WDA/HEVC…";
  return "WebSocket 已连接，等待 WDA/MJPEG…";
}

function runnerReadyText(picture: PictureWait): string {
  if (picture === "webrtc") return "Runner 已就绪，等待 WebRTC…";
  if (picture === "hevc") return "Runner 已就绪，等待 HEVC 首帧…";
  return "Runner 已就绪，等待 MJPEG 首帧…";
}

function preparingText(picture: "hevc" | "mjpeg"): string {
  if (picture === "hevc") return "等待 Runner 准备 WDA/HEVC…";
  return "等待 Runner 准备 WDA/MJPEG…";
}

async function currentPictureWait(): Promise<PictureWait> {
  if (!useMjpeg.value) return "webrtc";
  if (sessionPlatform() !== "ios") return "mjpeg";
  return resolveIosPicture();
}

/** 对齐 Flask：右侧抽屉默认收起，底栏「更多」切换。 */
const drawerOpen = ref(false);
const toolbarEl = ref<InstanceType<typeof RemoteToolbar> | null>(null);

async function closeTools() {
  drawerOpen.value = false;
  await nextTick();
  toolbarEl.value?.focusDrawerToggle();
}

const readonlySession = computed(
  () => (participantRole.value ?? remoteDialogState.value?.mode) === "viewer",
);

const stageStreaming = computed(() => {
  if (connecting.value) return false;
  if (useMjpeg.value) return Boolean(frameUrl.value);
  if (readonlySession.value) return webrtcConnected.value;
  // WebRTC：画面与控制通道分离就绪；未 open 前禁止触控，避免「能看不能点」。
  return webrtcConnected.value && inputReady.value;
});

watch(
  stageStreaming,
  (ready) => setRemoteStreamControlReady(ready),
  { immediate: true },
);

function webrtcStatusText(controlReady = inputReady.value): string {
  const viaWs = transportMode.value === "ws";
  if (readonlySession.value) {
    if (webrtcConnected.value || controlReady) {
      return viaWs ? "已连接 · WebSocket · 旁观中" : "已连接 · 旁观中";
    }
    return viaWs ? "已连接 · WebSocket" : "已连接 · HTTP";
  }
  if (controlReady) {
    return viaWs ? "已连接 · WebSocket · 控制就绪" : "已连接 · 控制就绪";
  }
  if (webrtcConnected.value) {
    return viaWs
      ? "画面已就绪，控制通道建立中… · WebSocket"
      : "画面已就绪，控制通道建立中…";
  }
  return viaWs ? "已连接 · WebSocket" : "已连接 · HTTP";
}

const title = computed(() => {
  const d = remoteDialogState.value?.device;
  const state = remoteDialogState.value;
  const role = state?.session?.participant_role;
  const prefix =
    role === "viewer" || (!state?.session && state?.mode === "viewer")
      ? "旁观"
      : "远程调试";
  return d ? `${prefix} · ${displayName(d)}` : prefix;
});

let sessionEnding = false;
let activeSessionAuth: { version: number; bearer: string } | null = null;

function handleRemoteSessionEnded(reason: string) {
  if (sessionEnding) return;
  sessionEnding = true;
  statusText.value = reason;
  notify(reason, "warn");
  void onClose();
}

function handleRemoteSessionFailed(reason: unknown) {
  if (sessionEnding) return;
  sessionEnding = true;
  statusText.value = "远控会话失败";
  // 兼容旧 Runner 上报的英文异常，避免直接显示可能含有环境凭据的底层异常。
  errorText.value = /^(?:webrtc:\s*)?aiortc (?:not installed|unavailable)\b/i.test(String(reason || ""))
    ? '执行节点无法加载 Android 远控依赖 aiortc。请在 Runner 的 Python 环境和 Autopilot-Platform 根目录执行 python -m pip install -e ".[runner_remote]"，重启 Runner 后重新连接。'
    : "请检查执行节点的远控日志后重新连接。";
  void teardown();
}

function ownParticipantId(): string {
  return String(remoteDialogState.value?.session?.participant_id || "").trim();
}

function isSignalingForThisPeer(msg: Record<string, unknown>): boolean {
  const mine = ownParticipantId();
  const pid = String(msg.participant_id || "").trim();
  if (!mine || !pid) return true;
  return pid === mine;
}

function sendWsEnvelope(
  channel: "signaling" | "media" | "command",
  name: string,
  payload: Record<string, unknown>,
): boolean {
  return Boolean(
    transport?.send({
      channel,
      type: channel === "command" ? "request" : "event",
      name,
      request_id: String(payload.request_id || ""),
      participant_id: remoteDialogState.value?.session?.participant_id || "",
      payload,
    }),
  );
}

const webrtc = useRemoteWebRtc({
  useMjpeg,
  webrtcConnected,
  inputReady,
  readonlySession,
  statusText,
  errorText,
  getSessionId: () => sessionId,
  getDialogSession: () => remoteDialogState.value?.session ?? undefined,
  isActiveSession: (session) => activeSession.value === session,
  ownParticipantId,
  isSignalingForThisPeer,
  webrtcStatusText,
  sendWsEnvelope,
  setMediaStream: (stream) => stageEl.value?.setMediaStream(stream),
  clearMediaStream: () => stageEl.value?.clearMediaStream(),
  onSessionFailed: handleRemoteSessionFailed,
  onSessionEnded: handleRemoteSessionEnded,
});

const {
  resetTouchThrottle,
  sendTouch,
  sendScroll,
  sendPinch,
  sendAndroidKey,
  sendIosHome,
  sendIosVolume,
  sendAndroidPower,
  sendAndroidAction,
  sendAndroidSwipe,
  sendIosSwipe,
} = useRemoteInputActions({
  readonlySession,
  useMjpeg,
  webrtcConnected,
  inputReady,
  transportMode,
  videoWidth,
  videoHeight,
  getSessionId: () => sessionId,
  getInputChannel: webrtc.getInputChannel,
  sendWsEnvelope,
});

watch(
  () => Boolean(remoteDialogState.value),
  (open) => setOverlayBusy(open),
  { immediate: true, flush: "sync" },
);

watch(
  () => remoteDialogState.value,
  async (s, _previous, onCleanup) => {
    let cancelled = false;
    onCleanup(() => { cancelled = true; });
    drawerOpen.value = false;
    await teardown();
    if (!s || cancelled || remoteDialogState.value !== s) return;
    sessionEnding = false;
    connecting.value = true;
    errorText.value = "";
    statusText.value =
      s.mode === "viewer" ? "加入旁观会话…" : "创建远控会话…";
    try {
      await loadPlatformBootstrap();
      if (cancelled || sessionEnding || remoteDialogState.value !== s) return;
      resetRemoteColdTrace("pending");
      markRemoteCold("ui.api.create.begin");
      const tApi = performance.now();
      const auth = { version: getAuthSessionVersion(), bearer: loadJwt() };
      const session =
        s.mode === "viewer"
          ? await joinRemoteSession(s.device)
          : await createRemoteSession(s.device);
      if (
        cancelled ||
        sessionEnding ||
        remoteDialogState.value !== s ||
        auth.version !== getAuthSessionVersion()
      ) {
        await releaseParticipant(session, auth);
        return;
      }
      resetRemoteColdTrace(session.id);
      markRemoteCold("ui.session.created", {
        platform: session.platform,
        api_ms: Math.round(performance.now() - tApi),
      });
      s.session = session;
      sessionId = session.id;
      activeSession.value = session;
      activeSessionAuth = auth;
      participantRole.value = session.participant_role;
      useMjpeg.value = prefersMjpeg(session);
      startTransport(session);
      configureRemoteCommandSender(sendReliableCommand);
      startStatusWatch(session.id);
      if (useMjpeg.value) {
        statusText.value = "等待 Runner 准备画面…";
        await startMjpeg(session);
        if (String(session.platform || "").toLowerCase() === "ios") {
          await publishIosPictureChoice(session);
          if (activeSession.value !== session) return;
          if (statusText.value === "等待 Runner 准备画面…") {
            const picture = await resolveIosPicture();
            if (activeSession.value === session) statusText.value = preparingText(picture);
          }
        }
      } else {
        statusText.value = "等待 Runner 就绪并协商 WebRTC…";
        await webrtc.startWebRtc(session);
      }
    } catch (e) {
      if (cancelled || sessionEnding || remoteDialogState.value !== s) return;
      errorText.value = e instanceof Error ? e.message : String(e);
      statusText.value = "失败";
      notify(errorText.value, "error");
      if (s.mode === "viewer") {
        s.resolve();
        return;
      }
    } finally {
      if (!cancelled && remoteDialogState.value === s) connecting.value = false;
    }
  },
  { immediate: true, flush: "sync" },
);

const STATUS_WATCH_CONNECTING_MS = 1_500;
const STATUS_WATCH_CONNECTED_MS = 10_000;

function applyParticipantRole(next: "controller" | "viewer") {
  const state = remoteDialogState.value;
  const current = state?.session;
  if (!current) return;
  const prev = current.participant_role;
  current.participant_role = next;
  participantRole.value = next;
  if (prev === next || connecting.value) return;
  if (useMjpeg.value) {
    statusText.value = next === "viewer" ? "已连接 · 旁观中" : statusText.value;
    return;
  }
  void webrtc.renegotiateWebRtc(current, true);
}

function startStatusWatch(sid: string) {
  if (statusTimer != null) window.clearInterval(statusTimer);
  let intervalMs = STATUS_WATCH_CONNECTING_MS;

  const tick = async () => {
    if (statusInFlight) return;
    statusInFlight = true;
    const gen = sessionGen;
    try {
      const info = await getRemoteSession(sid);
      if (sid !== sessionId || gen !== sessionGen) return;
      if (activeSessionAuth?.version === getAuthSessionVersion()) {
        activeSessionAuth.bearer = loadJwt();
      }
      const current = remoteDialogState.value?.session;
      if (current) {
        if (info.participant_id) current.participant_id = info.participant_id;
        current.viewer_count = info.viewer_count;
        applyParticipantRole(
          info.participant_role === "controller" ? "controller" : "viewer",
        );
      }
      if (info.status === "ready" && PRE_READY_STATUS.has(statusText.value)) {
        markRemoteCold("ui.runner.ready");
        const picture = await currentPictureWait();
        if (sid === sessionId && gen === sessionGen && PRE_READY_STATUS.has(statusText.value)) {
          statusText.value = runnerReadyText(picture);
        }
      }
      if (info.status === "connected") {
        markRunnerConnectedOnce();
      }
      if (
        info.status === "connected" &&
        !useMjpeg.value &&
        webrtcConnected.value &&
        !inputReady.value &&
        !statusText.value.includes("重协商")
      ) {
        statusText.value = webrtcStatusText(false);
      }
      if (info.status === "failed") {
        handleRemoteSessionFailed(info.error_message);
        return;
      }
      if (info.status === "closed") {
        handleRemoteSessionEnded("远控会话已结束");
        return;
      }
      const next =
        info.status === "connected"
          ? STATUS_WATCH_CONNECTED_MS
          : STATUS_WATCH_CONNECTING_MS;
      if (next !== intervalMs && statusTimer != null) {
        intervalMs = next;
        window.clearInterval(statusTimer);
        statusTimer = window.setInterval(() => void tick(), intervalMs);
      }
    } catch (e) {
      if (
        sid === sessionId &&
        gen === sessionGen &&
        e instanceof ApiHttpError &&
        (e.status === 401 || e.status === 403)
      ) {
        handleRemoteSessionEnded("远控会话权限已失效");
      }
    } finally {
      if (gen === sessionGen) statusInFlight = false;
    }
  };

  statusTimer = window.setInterval(() => void tick(), intervalMs);
}

async function publishIosPictureChoice(session: RemoteSessionInfo) {
  const hevcOk = await hevcSupport();
  if (activeSession.value !== session) return;
  if (!hevcOk || hevcGaveUp) {
    hevcGaveUp = true;
    sendReliableCommand({ t: "stream.configure", provider: "mjpeg" });
    return;
  }
  if (transportMode.value === "ws") {
    sendReliableCommand({ t: "stream.configure", provider: "hevc" });
  }
}

function startTransport(session: RemoteSessionInfo) {
  transport?.close();
  transport = connectRemoteTransport(session, {
    onMessage: (message) => {
      if (activeSession.value === session) handleTransportMessage(message);
    },
    onState: (state) => {
      if (activeSession.value !== session) return;
      if (state === "connecting") {
        if (useMjpeg.value || !webrtcConnected.value) {
          statusText.value = "正在连接 WebSocket…";
        }
        syncFallbackPoll(session.id);
      } else if (state === "open") {
        transportMode.value = "ws";
        if (String(session.platform || "").toLowerCase() === "ios") {
          if (!hevcDecoderUnsupported) hevcGaveUp = false;
          void publishIosPictureChoice(session);
        }
        markRemoteCold("ui.transport.open", { mode: "ws" });
        if (!useMjpeg.value && webrtcConnected.value) {
          statusText.value = webrtcStatusText();
        } else {
          void currentPictureWait().then((picture) => {
            if (
              activeSession.value === session &&
              transportMode.value === "ws" &&
              PRE_READY_STATUS.has(statusText.value)
            ) {
              statusText.value = wsConnectedText(picture);
            }
          });
        }
        syncFallbackPoll(session.id);
        void webrtc.drainSignaling(session.id);
        if (!useMjpeg.value) {
          void webrtc.recoverWebRtcAfterTransport(session);
        }
      } else if (state === "fallback") {
        transportMode.value = "http";
        if (String(session.platform || "").toLowerCase() === "ios") {
          hevcGaveUp = true;
          sendReliableCommand({ t: "stream.configure", provider: "mjpeg" });
        }
        markRemoteCold("ui.transport.fallback", { mode: "http" });
        if (!useMjpeg.value && webrtcConnected.value) {
          statusText.value = webrtcStatusText();
        } else {
          statusText.value = useMjpeg.value
            ? "WebSocket 不可用，HTTP 降级等待 MJPEG…"
            : "WebSocket 不可用，HTTP 降级…";
        }
        syncFallbackPoll(session.id);
        void webrtc.drainSignaling(session.id);
        if (!useMjpeg.value) {
          void webrtc.recoverWebRtcAfterTransport(session);
        }
      }
    },
  });
  startFallbackPoll(session.id);
}

function stopFallbackPoll() {
  if (pollTimer != null) {
    window.clearInterval(pollTimer);
    pollTimer = null;
  }
}

/** WS 在线时不 poll；WebRTC 协商完成前仍 HTTP drain 信令；HTTP 模式全量 poll。 */
function syncFallbackPoll(sid: string) {
  stopFallbackPoll();
  const intervalMs = useMjpeg.value ? 200 : 400;
  pollTimer = window.setInterval(() => {
    if (pollInFlight) return;
    pollInFlight = true;
    const gen = sessionGen;
    const run = async () => {
      try {
        if (useMjpeg.value) {
          if (transportMode.value !== "ws") await drainMedia(sid);
          return;
        }
        if (transportMode.value !== "ws" || webrtc.needsSignalingDrain()) {
          await webrtc.drainSignaling(sid);
        }
        if (transportMode.value !== "ws") await drainMedia(sid);
      } finally {
        if (gen === sessionGen) pollInFlight = false;
      }
    };
    void run();
  }, intervalMs);
}

function startFallbackPoll(sid: string) {
  syncFallbackPoll(sid);
}

async function handleTransportMessage(message: Record<string, unknown>) {
  if (message.binary instanceof ArrayBuffer) {
    applyBinaryMjpegFrame(message.binary);
    return;
  }
  if (String(message.name || "") === "transport.ready") return;
  const channel = String(message.channel || "");
  const nested =
    message.payload && typeof message.payload === "object"
      ? (message.payload as Record<string, unknown>)
      : message;
  if (channel === "media") {
    await processMediaMessage(nested);
  } else if (channel === "command") {
    const command =
      nested.payload && typeof nested.payload === "object"
        ? (nested.payload as RemoteCommandMessage)
        : (nested as RemoteCommandMessage);
    emitRemoteCommandMessage(command);
  } else if (channel === "signaling" || message.type === "answer" || message.type === "ice") {
    const envPid = String(message.participant_id || "").trim();
    const msg =
      envPid && !String(nested.participant_id || "").trim()
        ? { ...nested, participant_id: envPid }
        : nested;
    await webrtc.processSignalingMessage(msg);
  } else if (channel === "event") {
    const eventName = String(message.name || nested.name || nested.type || "");
    if (eventName === "session.closed") {
      if (nested.status === "failed") handleRemoteSessionFailed(nested.reason);
      else handleRemoteSessionEnded("远控会话已结束");
    } else if (eventName === "participant.left") {
      const left = String(nested.participant_id || message.participant_id || "").trim();
      if (left && left === ownParticipantId()) {
        handleRemoteSessionEnded("已离开旁观");
      }
    } else if (eventName === "control.transferred") {
      const controllerId = String(
        nested.controller_participant_id || nested.participant_id || "",
      ).trim();
      applyParticipantRole(
        controllerId && controllerId === ownParticipantId() ? "controller" : "viewer",
      );
    }
  }
}

async function startMjpeg(session: RemoteSessionInfo) {
  startFallbackPoll(session.id);
}

function onHevcFallback() {
  hevcDecoderUnsupported = true;
  if (hevcGaveUp) return;
  hevcGaveUp = true;
  statusText.value = "HEVC 不可用，改用 MJPEG…";
  sendReliableCommand({ t: "stream.configure", provider: "mjpeg" });
}

function onHevcKeyframe() {
  if (hevcGaveUp) return;
  sendReliableCommand({ t: "stream.keyframe" });
}

function onHevcFrame() {
  if (hevcGaveUp) return;
  frameUrl.value = "canvas";
  if (!mjpegConnectedHint) {
    mjpegConnectedHint = true;
    statusText.value = readonlySession.value
      ? "已连接 · HEVC · 旁观中"
      : "已连接 · HEVC";
  }
}

function applyBinaryMjpegFrame(buf: ArrayBuffer) {
  const unpacked = unpackBinaryFrame(buf);
  if (!unpacked) return;
  if (unpacked.kind === "hevc-config") {
    if (hevcGaveUp || !unpacked.description.byteLength) return;
    void stageEl.value?.pushHevcConfig(unpacked.codec, unpacked.description);
    return;
  }
  if (unpacked.kind === "hevc") {
    if (hevcGaveUp) return;
    stageEl.value?.pushHevcPacket(unpacked.packet);
    return;
  }
  if (unpacked.kind !== "image" || unpacked.bytes.byteLength < 2) return;
  stageEl.value?.closeHevc();
  if (unpacked.width > 0) videoWidth.value = unpacked.width;
  if (unpacked.height > 0) videoHeight.value = unpacked.height;
  pendingMjpeg = { bytes: unpacked.bytes, mime: unpacked.mime };
  if (!mjpegPaintScheduled) {
    mjpegPaintScheduled = true;
    mjpegRafId = requestAnimationFrame(paintLatestMjpegFrame);
  }
}

function paintLatestMjpegFrame() {
  mjpegRafId = null;
  mjpegPaintScheduled = false;
  const pending = pendingMjpeg;
  pendingMjpeg = null;
  if (!pending || !activeSession.value) return;
  const gen = sessionGen;
  void stageEl.value?.applyMjpegFrame(pending.bytes, pending.mime).then((ok) => {
    if (!ok || gen !== sessionGen || !activeSession.value) return;
    frameUrl.value = "canvas";
    if (!mjpegConnectedHint) {
      mjpegConnectedHint = true;
      statusText.value = "已连接 · MJPEG";
    }
  });
}

async function processMediaMessage(msg: Record<string, unknown>) {
  const type = String(msg.type || msg.name || "");
  const frame =
    type === "frame"
      ? msg
      : msg.payload && typeof msg.payload === "object"
        ? (msg.payload as Record<string, unknown>)
        : msg;
  if (type === "command_reply") {
    emitRemoteCommandMessage(frame as RemoteCommandMessage);
    return;
  }
  if (type !== "frame") return;
  stageEl.value?.closeHevc();
  const b64 = String(frame.data_b64 || "");
  if (!b64) return;
  const w = Number(frame.width || 0);
  const h = Number(frame.height || 0);
  if (w > 0) videoWidth.value = w;
  if (h > 0) videoHeight.value = h;
  pendingMjpeg = {
    bytes: jpegB64ToBytes(b64),
    mime: String(frame.mime || "image/jpeg"),
  };
  if (!mjpegPaintScheduled) {
    mjpegPaintScheduled = true;
    mjpegRafId = requestAnimationFrame(paintLatestMjpegFrame);
  }
}

function sendReliableCommand(message: RemoteCommandMessage): boolean | Promise<boolean> {
  if (readonlySession.value) {
    const name = String(message.t || message.name || "").trim();
    if (!VIEWER_READONLY_COMMANDS.has(name)) return false;
  }
  const adbChannel = webrtc.getAdbChannel();
  if (adbChannel?.readyState === "open") {
    adbChannel.send(JSON.stringify(message));
    return true;
  }
  if (sendWsEnvelope("command", String(message.t || "command"), message)) {
    return true;
  }
  if (!sessionId) return false;
  const requestId = String(message.request_id || crypto.randomUUID());
  const name = String(message.t || "command");
  const { t: _t, request_id: _r, ...payload } = message;
  return apiPostRemoteCommand(sessionId, name, payload, requestId)
    .then(() => true)
    .catch(() => false);
}

async function drainMedia(sid: string) {
  try {
    const { messages, session_status } = await pollMedia(sid);
    if (sid !== sessionId) return;
    if (session_status === "failed") return; // 同信令轮询，由会话详情提供失败原因。
    if (session_status === "closed") {
      handleRemoteSessionEnded("远控会话已结束");
      return;
    }
    for (const msg of messages) {
      await processMediaMessage(msg);
    }
  } catch {
    /* ignore */
  }
}

async function releaseParticipant(
  session: RemoteSessionInfo,
  auth: NonNullable<typeof activeSessionAuth>,
) {
  // Late create/join responses belong to the original browser session.
  const bearer = auth.version === getAuthSessionVersion() ? loadJwt() : auth.bearer;
  if (!bearer) return;
  const controller = new AbortController();
  const timeout = window.setTimeout(() => controller.abort(), 5_000);
  try {
    if (session.participant_role === "viewer") {
      if (session.participant_id) {
        await apiLeaveRemoteParticipant(session.id, session.participant_id, bearer, controller.signal);
      }
    } else {
      await closeRemoteSession(session.id, bearer, controller.signal);
    }
  } catch {
    /* Session may already have ended on the runner. */
  } finally {
    window.clearTimeout(timeout);
  }
}

async function teardown() {
  sessionGen += 1;
  pollInFlight = false;
  statusInFlight = false;
  if (mjpegRafId != null) {
    cancelAnimationFrame(mjpegRafId);
    mjpegRafId = null;
  }
  const session = activeSession.value;
  const auth = activeSessionAuth;
  activeSession.value = null;
  activeSessionAuth = null;
  sessionId = "";
  setRemoteStreamControlReady(false);
  configureRemoteCommandSender(null);
  transport?.close();
  transport = null;
  stopFallbackPoll();
  resetTouchThrottle();
  if (statusTimer != null) {
    window.clearInterval(statusTimer);
    statusTimer = null;
  }
  webrtc.closePeer();
  stageEl.value?.clearMediaStream();
  stageEl.value?.clearMjpegFrame();
  stageEl.value?.closeHevc();
  frameUrl.value = "";
  connecting.value = false;
  useMjpeg.value = false;
  hevcGaveUp = false;
  hevcDecoderUnsupported = false;
  hevcSupportPromise = null;
  pendingMjpeg = null;
  mjpegPaintScheduled = false;
  mjpegConnectedHint = false;
  participantRole.value = null;
  if (session && auth) await releaseParticipant(session, auth);
}

function onClose() {
  const dialog = remoteDialogState.value;
  sessionEnding = true;
  if (dialog) dialog.resolve();
}

function releaseParticipantKeepalive(
  session: RemoteSessionInfo,
  auth: NonNullable<typeof activeSessionAuth>,
) {
  const bearer = auth.version === getAuthSessionVersion() ? loadJwt() : auth.bearer;
  if (!bearer) return;
  const targetPath =
    session.participant_role === "viewer"
      ? session.participant_id
        ? `/api/v1/device-remote-sessions/${encodeURIComponent(session.id)}/participants/${encodeURIComponent(session.participant_id)}`
        : ""
      : `/api/v1/device-remote-sessions/${encodeURIComponent(session.id)}`;
  if (!targetPath) return;
  try {
    void api(targetPath, {
      method: "DELETE",
      bearer,
      keepalive: true,
      useOrgContext: false,
    }).catch(() => undefined);
  } catch {
    /* ignore unload network errors */
  }
}

function handlePageUnload() {
  const session = activeSession.value;
  const auth = activeSessionAuth;
  if (session && auth) {
    releaseParticipantKeepalive(session, auth);
    activeSession.value = null;
    activeSessionAuth = null;
  }
  void teardown();
}

onMounted(() => {
  window.addEventListener("pagehide", handlePageUnload);
  window.addEventListener("beforeunload", handlePageUnload);
});

onBeforeUnmount(() => {
  window.removeEventListener("pagehide", handlePageUnload);
  window.removeEventListener("beforeunload", handlePageUnload);
  void teardown();
});

function onDimensions(width: number, height: number) {
  if (width > 0) videoWidth.value = width;
  if (height > 0) videoHeight.value = height;
}
</script>

<template>
  <ApModal
    v-if="remoteDialogState"
    xwide
    :title="title"
    :close-on-backdrop="false"
    @close="onClose"
  >
    <div class="remote-head">
      <p class="remote-status" :class="{ ok: stageStreaming }" role="status">{{ statusText }}</p>
      <p v-if="errorText" class="ap-field-error" role="alert">{{ errorText }}</p>
    </div>
    <div class="remote-workbench" :class="{ 'with-drawer': drawerOpen }">
      <div class="remote-main">
        <RemoteStage
          ref="stageEl"
          :use-mjpeg="useMjpeg"
          :frame-url="frameUrl"
          :connecting="connecting"
          :platform="activeSession?.platform || remoteDialogState.device.platform"
          :failure="errorText && !stageStreaming && !connecting ? errorText : undefined"
          :readonly="readonlySession"
          :streaming="stageStreaming"
          :resolution-width="videoWidth"
          :resolution-height="videoHeight"
          @dimensions="onDimensions"
          @hevc-frame="onHevcFrame"
          @hevc-fallback="onHevcFallback"
          @hevc-keyframe="onHevcKeyframe"
          @touch="sendTouch"
          @scroll="sendScroll"
          @pinch="sendPinch"
        />
        <RemoteToolbar
          ref="toolbarEl"
          :platform="activeSession?.platform || remoteDialogState.device.platform"
          :readonly="readonlySession || !stageStreaming"
          :drawer-open="drawerOpen"
          :drawer-available="Boolean(activeSession)"
          @android-key="sendAndroidKey"
          @android-action="sendAndroidAction"
          @android-swipe="sendAndroidSwipe"
          @ios-home="sendIosHome"
          @ios-volume="sendIosVolume"
          @ios-swipe="sendIosSwipe"
          @toggle-drawer="drawerOpen = !drawerOpen"
        />
      </div>
      <template v-if="activeSession">
        <RemoteSideDrawer
          id="remote-tools"
          v-show="drawerOpen"
          :platform="activeSession.platform"
          :readonly="readonlySession"
          :status="statusText"
          :error="errorText"
          :transport-mode="transportMode"
          @close="closeTools"
          @android-key="sendAndroidKey"
          @android-power="sendAndroidPower"
          @android-action="sendAndroidAction"
        />
      </template>
    </div>
    <template #actions>
      <button type="button" class="ap-btn ghost" @click="onClose">关闭</button>
    </template>
  </ApModal>
</template>

<style scoped>
.remote-head {
  display: grid;
  gap: 0.35rem;
  margin-bottom: 0.75rem;
  flex-shrink: 0;
}

.remote-head .ap-field-error {
  margin: 0;
  overflow-wrap: anywhere;
}

.remote-status {
  margin: 0;
  font-size: var(--font-size-meta);
  color: var(--muted);
}

.remote-status.ok {
  color: var(--ok-soft-fg, var(--ok));
}

.remote-workbench {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: var(--space-3);
  flex: 1;
  height: clamp(340px, calc(100dvh - 212px), 760px);
  align-items: stretch;
}

.remote-main {
  display: flex;
  flex-direction: column;
  flex: 1;
  min-width: 0;
  min-height: 0;
}

@media (min-width: 901px) {
  .remote-workbench.with-drawer {
    grid-template-columns: minmax(0, 1fr) clamp(280px, 30vw, 380px);
  }
}

@media (max-width: 900px) {
  .remote-workbench {
    height: auto;
    grid-auto-rows: minmax(0, auto);
  }
  .remote-main {
    height: max(320px, calc(100dvh - 210px));
  }
  .remote-workbench.with-drawer .remote-main {
    height: clamp(260px, 50dvh, 480px);
  }
}
</style>
