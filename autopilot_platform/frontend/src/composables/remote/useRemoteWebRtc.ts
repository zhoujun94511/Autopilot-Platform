import type { ComputedRef, Ref } from "vue";
import {
  getRemoteSession,
  pollSignaling,
  postSignaling,
  type RemoteSessionInfo,
} from "../useRemoteSession";
import {
  emitRemoteCommandMessage,
  type RemoteCommandMessage,
} from "./useRemoteCommands";
import { remoteStreamStats } from "./useRemoteStream";
import { markRemoteCold, summaryRemoteCold } from "./remoteColdTrace";
import { useRemoteQualityStats } from "./useRemoteQualityStats";

const RTC_CONFIG: RTCConfiguration = {
  iceServers: [{ urls: "stun:stun.l.google.com:19302" }],
  bundlePolicy: "max-bundle",
  rtcpMuxPolicy: "require",
};

const MAX_OFFER_RETRIES = 5;
/** 首次 handle_offer 冷启动约 5–8s；12s 首重试避免抢跑。 */
const FIRST_OFFER_RETRY_MS = 12000;
const OFFER_RETRY_INTERVAL_MS = 4000;
const INPUT_CHANNEL_RECOVERY_MS = 2500;

export interface RemoteWebRtcOptions {
  useMjpeg: Ref<boolean>;
  webrtcConnected: Ref<boolean>;
  inputReady: Ref<boolean>;
  readonlySession: ComputedRef<boolean>;
  statusText: Ref<string>;
  errorText: Ref<string>;
  getSessionId: () => string;
  getDialogSession: () => RemoteSessionInfo | undefined;
  isActiveSession: (session: RemoteSessionInfo) => boolean;
  ownParticipantId: () => string;
  isSignalingForThisPeer: (msg: Record<string, unknown>) => boolean;
  webrtcStatusText: (controlReady?: boolean) => string;
  sendWsEnvelope: (
    channel: "signaling" | "media" | "command",
    name: string,
    payload: Record<string, unknown>,
  ) => boolean;
  setMediaStream: (stream: MediaStream) => void;
  clearMediaStream: () => void;
  onSessionFailed: (reason: unknown) => void;
  onSessionEnded: (reason: string) => void;
}

export function useRemoteWebRtc(options: RemoteWebRtcOptions) {
  let pc: RTCPeerConnection | null = null;
  let inputChannel: RTCDataChannel | null = null;
  let adbChannel: RTCDataChannel | null = null;
  let offerRetryTimer: number | null = null;
  let offerRetryCount = 0;
  let pcRenegotiating = false;
  /** startWebRtc 进行中：避免 transport.onOpen 抢先 resend offer。 */
  let webrtcBootstrapPending = false;
  let pcRecoverTimer: number | null = null;
  let inputRecoverTimer: number | null = null;

  const { startStatsPolling, stopStatsPolling } = useRemoteQualityStats();

  function getInputChannel(): RTCDataChannel | null {
    return inputChannel;
  }

  function getAdbChannel(): RTCDataChannel | null {
    return adbChannel;
  }

  function clearInputRecoverTimer() {
    if (inputRecoverTimer != null) {
      window.clearTimeout(inputRecoverTimer);
      inputRecoverTimer = null;
    }
  }

  function clearPcRecoveryTimer() {
    if (pcRecoverTimer != null) {
      window.clearTimeout(pcRecoverTimer);
      pcRecoverTimer = null;
    }
  }

  function stopOfferRetry() {
    if (offerRetryTimer != null) {
      window.clearTimeout(offerRetryTimer);
      offerRetryTimer = null;
    }
    offerRetryCount = 0;
  }

  function scheduleInputChannelRecovery(session: RemoteSessionInfo) {
    if (inputRecoverTimer != null) window.clearTimeout(inputRecoverTimer);
    inputRecoverTimer = window.setTimeout(() => {
      inputRecoverTimer = null;
      if (options.useMjpeg.value || !pc || pc.connectionState !== "connected") return;
      if (options.inputReady.value && inputChannel?.readyState === "open") return;
      options.statusText.value = "控制通道未就绪，正在重协商…";
      void renegotiateWebRtc(session);
    }, INPUT_CHANNEL_RECOVERY_MS);
  }

  function schedulePcRecovery(session: RemoteSessionInfo) {
    if (pcRecoverTimer != null) window.clearTimeout(pcRecoverTimer);
    pcRecoverTimer = window.setTimeout(() => {
      pcRecoverTimer = null;
      if (!pc || pc.connectionState === "connected") return;
      if (pc.connectionState === "disconnected") {
        void renegotiateWebRtc(session);
        return;
      }
      if (pc.connectionState === "failed") {
        void renegotiateWebRtc(session);
      }
    }, 2500);
  }

  async function waitForRunnerReady(sid: string, timeoutMs = 65000): Promise<boolean> {
    const t0 = performance.now();
    while (sid === options.getSessionId() && performance.now() - t0 < timeoutMs) {
      try {
        const info = await getRemoteSession(sid);
        if (sid !== options.getSessionId()) return false;
        if (info.status === "ready" || info.status === "connected") {
          markRemoteCold("ui.runner.ready.wait", {
            waited_ms: Math.round(performance.now() - t0),
          });
          return true;
        }
        if (info.status === "failed") {
          options.onSessionFailed(info.error_message);
          return false;
        }
      } catch {
        /* ignore */
      }
      await new Promise((resolve) => window.setTimeout(resolve, 300));
    }
    return false;
  }

  async function resendWebRtcOfferIfNeeded(sid: string) {
    if (!pc || options.useMjpeg.value || pc.remoteDescription) return;
    const desc = pc.localDescription;
    if (!desc?.sdp) return;
    const offerBody = {
      type: "offer",
      sdp: desc.sdp,
      from_role: "browser",
      participant_id: options.ownParticipantId(),
      participant_role: options.readonlySession.value ? "viewer" : "controller",
    };
    if (!options.sendWsEnvelope("signaling", "offer", offerBody)) {
      await postSignaling(sid, "offer", offerBody).catch(() => undefined);
    }
    markRemoteCold("ui.offer.resend", { sdp_bytes: desc.sdp.length });
  }

  function scheduleOfferRetry(sid: string, delayMs: number) {
    if (offerRetryTimer != null) {
      window.clearTimeout(offerRetryTimer);
    }
    offerRetryTimer = window.setTimeout(() => {
      offerRetryTimer = null;
      if (!pc || options.useMjpeg.value || pc.remoteDescription) {
        return;
      }
      if (offerRetryCount >= MAX_OFFER_RETRIES) {
        if (!pc.remoteDescription) {
          options.errorText.value = "WebRTC 协商超时，请关闭后重新打开远控";
          options.statusText.value = "协商失败";
        }
        return;
      }
      offerRetryCount += 1;
      void resendWebRtcOfferIfNeeded(sid);
      scheduleOfferRetry(sid, OFFER_RETRY_INTERVAL_MS);
    }, delayMs);
  }

  function startOfferRetry(sid: string) {
    stopOfferRetry();
    scheduleOfferRetry(sid, FIRST_OFFER_RETRY_MS);
  }

  /** WS 在线时仍须 drain DB 信令队列，直至 answer 落地（Platform 重启后 answer 常先入队）。 */
  function needsSignalingDrain(): boolean {
    if (options.useMjpeg.value || !pc) return false;
    if (!pc.remoteDescription) return true;
    const st = pc.connectionState;
    return st !== "connected" && st !== "closed";
  }

  async function processSignalingMessage(msg: Record<string, unknown>) {
    if (!pc) return;
    if (!options.isSignalingForThisPeer(msg)) return;
    const type = String(msg.type || msg.name || "");
    if (type === "answer" && msg.sdp) {
      if (pc.remoteDescription?.type === "answer") return;
      try {
        await pc.setRemoteDescription({
          type: "answer",
          sdp: String(msg.sdp),
        });
        markRemoteCold("ui.answer.received", { sdp_bytes: String(msg.sdp).length });
        stopOfferRetry();
        options.errorText.value = "";
        options.statusText.value = "已收到 Answer，等待媒体…";
      } catch (e) {
        options.errorText.value = e instanceof Error ? e.message : String(e);
      }
    } else if (type === "ice" && msg.candidate) {
      const cand = msg.candidate as RTCIceCandidateInit;
      if (cand.candidate) {
        await pc.addIceCandidate(cand).catch(() => undefined);
      }
    }
  }

  async function drainSignaling(sid: string) {
    if (!pc) return;
    try {
      const { messages, session_status } = await pollSignaling(sid);
      if (sid !== options.getSessionId()) return;
      if (session_status === "failed") return; // 状态轮询会读取并显示执行节点的错误。
      if (session_status === "closed") {
        options.onSessionEnded("远控会话已结束");
        return;
      }
      for (const msg of messages) {
        await processSignalingMessage(msg);
      }
    } catch {
      /* poll 失败不打断会话 */
    }
  }

  async function startWebRtc(session: RemoteSessionInfo) {
    const sid = session.id;
    if (!options.isActiveSession(session)) return;
    const iceServers = session.ice_servers.length ? session.ice_servers : RTC_CONFIG.iceServers;
    const peer = new RTCPeerConnection({ ...RTC_CONFIG, iceServers });
    pc = peer;
    const isCurrent = () => options.isActiveSession(session) && pc === peer;
    webrtcBootstrapPending = true;
    try {
      pc.addTransceiver("video", { direction: "recvonly" });
      // 对齐 WebAppFlaskscrcpy：浏览器只建 bootstrap；input 由 Runner 创建。
      const bootstrap = pc.createDataChannel("client-bootstrap", { ordered: true });
      bootstrap.addEventListener("open", () => {
        try {
          bootstrap.close();
        } catch {
          /* ignore */
        }
      });
      pc.ondatachannel = (ev) => {
        if (!isCurrent()) return;
        const ch = ev.channel;
        if (ch.label === "input") {
          inputChannel = ch;
          ch.addEventListener("open", () => {
            if (!isCurrent()) return;
            options.inputReady.value = true;
            clearInputRecoverTimer();
            options.errorText.value = "";
            markRemoteCold("ui.input_dc.open");
            if (pc?.connectionState === "connected") {
              options.statusText.value = options.webrtcStatusText(true);
              summaryRemoteCold("control_ready");
            }
          });
          ch.addEventListener("close", () => {
            if (inputChannel === ch) {
              inputChannel = null;
              options.inputReady.value = false;
            }
          });
        }
        if (ch.label === "adb") {
          adbChannel = ch;
          ch.addEventListener("message", (message) => {
            if (!isCurrent()) return;
            try {
              const parsed = JSON.parse(String(message.data || "{}"));
              if (parsed && typeof parsed === "object") {
                emitRemoteCommandMessage(parsed as RemoteCommandMessage);
              }
            } catch {
              /* ignore invalid adb payload */
            }
          });
        }
      };

      pc.ontrack = (ev) => {
        if (!isCurrent()) return;
        const stream = ev.streams[0] || new MediaStream([ev.track]);
        options.setMediaStream(stream);
        options.webrtcConnected.value = true;
        markRemoteCold("ui.ontrack", { framesDecoded: remoteStreamStats.framesDecoded });
        options.statusText.value = options.webrtcStatusText();
        const currentSession = options.getDialogSession();
        if (
          currentSession &&
          !options.useMjpeg.value &&
          !options.inputReady.value &&
          !options.readonlySession.value
        ) {
          scheduleInputChannelRecovery(currentSession);
        }
      };

      pc.onicecandidate = (ev) => {
        if (!isCurrent() || !ev.candidate || !sid) return;
        const body = {
          type: "ice",
          candidate: ev.candidate.toJSON() as Record<string, unknown>,
          from_role: "browser",
          participant_id: options.ownParticipantId(),
        };
        if (!options.sendWsEnvelope("signaling", "ice", body)) {
          void postSignaling(sid, "ice", body).catch(() => undefined);
        }
      };

      pc.onconnectionstatechange = () => {
        if (!isCurrent()) return;
        const st = pc?.connectionState || "";
        const currentSession = options.getDialogSession();
        options.webrtcConnected.value = st === "connected";
        if (st === "connected") {
          markRemoteCold("ui.pc.connected");
          options.statusText.value = options.webrtcStatusText();
          clearPcRecoveryTimer();
          stopOfferRetry();
        }
        if (st === "disconnected") {
          options.statusText.value = "连接波动，等待恢复…";
          if (currentSession) schedulePcRecovery(currentSession);
        }
        if (st === "failed") {
          options.statusText.value = "媒体连接失败，正在重协商…";
          if (currentSession) void renegotiateWebRtc(currentSession);
        }
      };
      startStatsPolling(() => pc, 2000);

      options.statusText.value = "等待 Runner 就绪…";
      const runnerReady = await waitForRunnerReady(sid);
      if (!isCurrent()) return;
      if (!runnerReady) {
        options.errorText.value = "Runner 未在时限内就绪，请关闭后重试";
        options.statusText.value = "Runner 未就绪";
        return;
      }

      const offer = await peer.createOffer();
      if (!isCurrent()) return;
      await peer.setLocalDescription(offer);
      if (!isCurrent()) return;
      const offerBody = {
        type: "offer",
        sdp: offer.sdp || "",
        from_role: "browser",
        participant_id: options.ownParticipantId(),
        participant_role: options.readonlySession.value ? "viewer" : "controller",
      };
      if (!options.sendWsEnvelope("signaling", "offer", offerBody)) {
        await postSignaling(sid, "offer", offerBody);
      }
      if (!isCurrent()) return;
      markRemoteCold("ui.offer.sent", { sdp_bytes: (offer.sdp || "").length });
      startOfferRetry(sid);
      void drainSignaling(sid);
    } finally {
      if (isCurrent()) webrtcBootstrapPending = false;
    }
  }

  async function renegotiateWebRtc(session: RemoteSessionInfo, force = false) {
    if (options.useMjpeg.value || pcRenegotiating) return;
    if (
      !force &&
      options.inputReady.value &&
      options.webrtcConnected.value &&
      remoteStreamStats.framesDecoded > 0 &&
      pc?.remoteDescription
    ) {
      return;
    }
    pcRenegotiating = true;
    clearPcRecoveryTimer();
    clearInputRecoverTimer();
    stopOfferRetry();
    options.statusText.value = "正在重协商 WebRTC…";
    try {
      stopStatsPolling();
      try {
        inputChannel?.close();
      } catch {
        /* ignore */
      }
      inputChannel = null;
      options.inputReady.value = false;
      options.webrtcConnected.value = false;
      try {
        adbChannel?.close();
      } catch {
        /* ignore */
      }
      adbChannel = null;
      try {
        pc?.close();
      } catch {
        /* ignore */
      }
      pc = null;
      options.clearMediaStream();
      await startWebRtc(session);
    } finally {
      pcRenegotiating = false;
    }
  }

  /** WS 恢复后：无远端 SDP、连接未就绪、或画面有了但 input DC 未开 → 重协商。 */
  async function recoverWebRtcAfterTransport(session: RemoteSessionInfo) {
    if (options.useMjpeg.value) return;
    if (webrtcBootstrapPending) return;
    if (!pc) {
      await resendWebRtcOfferIfNeeded(session.id);
      return;
    }
    const st = pc.connectionState;
    if (st === "connected" && pc.remoteDescription) {
      if (remoteStreamStats.framesDecoded > 0 && options.inputReady.value) return;
      if (remoteStreamStats.framesDecoded > 0 && !options.inputReady.value) {
        options.statusText.value = "画面已就绪，正在建立控制通道…";
        scheduleInputChannelRecovery(session);
        return;
      }
      options.statusText.value = "连接已建立但无画面，正在重协商…";
      await renegotiateWebRtc(session);
      return;
    }
    if (st === "disconnected") {
      options.statusText.value = "连接波动，等待恢复…";
      schedulePcRecovery(session);
      return;
    }
    await renegotiateWebRtc(session);
  }

  function closePeer() {
    webrtcBootstrapPending = false;
    stopOfferRetry();
    clearPcRecoveryTimer();
    clearInputRecoverTimer();
    pcRenegotiating = false;
    stopStatsPolling();
    try {
      inputChannel?.close();
    } catch {
      /* ignore */
    }
    inputChannel = null;
    try {
      adbChannel?.close();
    } catch {
      /* ignore */
    }
    adbChannel = null;
    try {
      pc?.close();
    } catch {
      /* ignore */
    }
    pc = null;
    options.webrtcConnected.value = false;
    options.inputReady.value = false;
  }

  return {
    getInputChannel,
    getAdbChannel,
    startWebRtc,
    renegotiateWebRtc,
    recoverWebRtcAfterTransport,
    processSignalingMessage,
    drainSignaling,
    needsSignalingDrain,
    closePeer,
  };
}
