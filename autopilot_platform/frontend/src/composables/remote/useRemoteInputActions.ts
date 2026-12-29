import type { ComputedRef, Ref } from "vue";
import { postMedia } from "../useRemoteSession";
import {
  dispatchRemoteCommand,
  type RemoteCommandMessage,
} from "./useRemoteCommands";
import { toDataChannelEvent } from "./scrcpyInputProtocol";

/** 仅 HTTP 降级：move 节流，避免 iOS(MJPEG)/Android 兜底路径刷屏 POST。 */
const TOUCH_MOVE_INTERVAL_MS = 50;

export interface RemoteInputActionsOptions {
  readonlySession: ComputedRef<boolean>;
  useMjpeg: Ref<boolean>;
  webrtcConnected: Ref<boolean>;
  inputReady: Ref<boolean>;
  transportMode: Ref<string>;
  videoWidth: Ref<number>;
  videoHeight: Ref<number>;
  getSessionId: () => string;
  getInputChannel: () => RTCDataChannel | null;
  sendWsEnvelope: (
    channel: "signaling" | "media" | "command",
    name: string,
    payload: Record<string, unknown>,
  ) => boolean;
}

export function useRemoteInputActions(options: RemoteInputActionsOptions) {
  let lastTouchMoveAt = 0;

  function resetTouchThrottle() {
    lastTouchMoveAt = 0;
  }

  /** Platform 兜底：WS media → 最后才 HTTP poll（WebApp 无此层，因无 Platform 中继）。 */
  function emitInputFallback(payload: Record<string, unknown>): boolean {
    if (options.readonlySession.value) return false;
    const sessionId = options.getSessionId();
    if (!sessionId) return false;
    if (
      options.sendWsEnvelope("media", "input", {
        type: "input",
        from_role: "browser",
        payload,
      })
    ) {
      return true;
    }
    void postMedia(sessionId, {
      type: "input",
      from_role: "browser",
      payload,
    }).catch(() => undefined);
    return false;
  }

  /**
   * 与 WebAppFlaskscrcpy useScrcpySession.emitTo 相同：触控/滚轮/按键走 input DataChannel。
   * Platform 仅在 DC 不可写时经 WS media 中继（非每帧 HTTP POST）。
   */
  function emitTo(type: string, payload: Record<string, unknown> = {}): boolean {
    if (options.readonlySession.value) return false;
    const dcEvent = toDataChannelEvent(type, payload);
    if (!dcEvent) return false;
    const inputChannel = options.getInputChannel();
    if (
      !options.useMjpeg.value &&
      options.webrtcConnected.value &&
      options.inputReady.value &&
      inputChannel?.readyState === "open"
    ) {
      try {
        inputChannel.send(JSON.stringify(dcEvent));
        return true;
      } catch {
        /* fall through */
      }
    }
    return emitInputFallback(dcEvent);
  }

  function sendTouch(payload: { x: number; y: number; action: number }) {
    if (
      payload.action === 2 &&
      options.transportMode.value === "http" &&
      Date.now() - lastTouchMoveAt < TOUCH_MOVE_INTERVAL_MS
    ) {
      return;
    }
    if (payload.action === 2) lastTouchMoveAt = Date.now();
    emitTo("touch", payload);
  }

  function sendScroll(payload: { x: number; y: number; h: number; v: number }) {
    emitTo("scroll", payload);
  }

  function sendPinch(payload: { x: number; y: number; scale: number }) {
    emitTo("pinch", payload);
  }

  /** 与 WebApp sendKey：down + up 各一条（DC 上无 HTTP 请求）。 */
  function sendAndroidKey(code: number) {
    emitTo("key", { keycode: code, action: 0 });
    emitTo("key", { keycode: code, action: 1 });
  }

  async function sendIosHardwareButton(command: RemoteCommandMessage) {
    // 不等 ack：sendRemoteCommand 要等 button.ack，媒体通道对不上 request_id 会空等 12s，看起来像没点。
    try {
      const ok = await dispatchRemoteCommand({
        ...command,
        request_id: crypto.randomUUID(),
      });
      if (!ok) emitInputFallback(command);
    } catch {
      emitInputFallback(command);
    }
  }

  async function sendIosHome() {
    await sendIosHardwareButton({ t: "home" });
  }

  async function sendIosVolume(name: "volumeup" | "volumedown") {
    await sendIosHardwareButton({ t: "press_button", name });
  }

  function sendAndroidPower(mode: 0 | 2) {
    emitTo("set_power_mode", { mode });
  }

  function sendAndroidAction(
    action: "rotate" | "expandNotification" | "expandSettings" | "collapse",
  ) {
    const typeMap = {
      rotate: "rotate_device",
      expandNotification: "expand_notification",
      expandSettings: "expand_settings",
      collapse: "collapse_panels",
    } as const;
    emitTo(typeMap[action], {});
  }

  function sendAndroidSwipe(direction: "up" | "down" | "left" | "right") {
    const w = options.videoWidth.value > 0 ? options.videoWidth.value : 1080;
    const h = options.videoHeight.value > 0 ? options.videoHeight.value : 1920;
    const cx = w / 2;
    const cy = h / 2;
    const delta = Math.min(w, h) * 0.22;
    let sx = cx;
    let sy = cy;
    let ex = cx;
    let ey = cy;
    if (direction === "up") {
      sy = cy + delta;
      ey = cy - delta;
    } else if (direction === "down") {
      sy = cy - delta;
      ey = cy + delta;
    } else if (direction === "left") {
      sx = cx + delta;
      ex = cx - delta;
    } else {
      sx = cx - delta;
      ex = cx + delta;
    }
    emitTo("swipe", {
      start: [sx, sy],
      end: [ex, ey],
      duration: 200,
    });
  }

  function sendIosSwipe(direction: "up" | "down" | "left" | "right") {
    // 与 WebAppFlaskauto-iOS DeviceStage.dir 相同：1000×1000 归一化盒，后端按比例映射。
    const box = 1000;
    const c = 500;
    const near = 320;
    const far = 680;
    const map = {
      up: { startX: c, startY: far, endX: c, endY: near },
      down: { startX: c, startY: near, endX: c, endY: far },
      left: { startX: far, startY: c, endX: near, endY: c },
      right: { startX: near, startY: c, endX: far, endY: c },
    } as const;
    const s = map[direction];
    emitInputFallback({
      t: "swipe",
      ...s,
      display_width: box,
      display_height: box,
      duration: 180,
    });
  }

  return {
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
  };
}
