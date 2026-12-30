import type { RemoteEnvelope } from "../../api/remote";
import { remoteWebSocketUrl } from "../../api/bootstrap";
import type { RemoteSessionInfo } from "../useRemoteSession";

export type RemoteTransportHandlers = {
  onMessage: (message: Record<string, unknown>) => void | Promise<void>;
  onState?: (state: "connecting" | "open" | "fallback" | "closed") => void;
  /** 可选：建连/重连时获取最新 access_token（同步或异步），避免复用已过期 token。 */
  getAccessToken?: () => Promise<string | null> | string | null;
};

export type RemoteTransport = {
  mode: "ws" | "http";
  send: (message: RemoteEnvelope) => boolean;
  close: () => void;
};

/** 首帧 auth 后仍无 transport.ready 才标记 fallback（不断开 CONNECTING）。 */
const WS_READY_TIMEOUT_MS = 8000;
const WS_RECONNECT_BASE_MS = 500;
const WS_RECONNECT_MAX_MS = 8000;

/**
 * WS 优先，断线自动重连（对齐 WebAppFlaskscrcpy：信令恢复后由上层重发 offer）。
 * Browser 鉴权走首帧 ``{type:"auth", access_token}``。
 */
export function connectRemoteTransport(
  session: RemoteSessionInfo,
  handlers: RemoteTransportHandlers,
): RemoteTransport {
  let socket: WebSocket | null = null;
  let mode: "ws" | "http" = "http";
  let closedByClient = false;
  let ready = false;
  let readyTimer: number | null = null;
  let reconnectTimer: number | null = null;
  let reconnectAttempt = 0;
  let fellBack = false;

  const params = new URLSearchParams({ role: "browser" });
  if (session.participant_id) {
    params.set("participant_id", session.participant_id);
  }
  params.set(
    "connection_id",
    session.participant_id
      ? `browser-${session.participant_id}`
      : `browser-${session.id}`,
  );

  function clearReadyTimer() {
    if (readyTimer != null) window.clearTimeout(readyTimer);
    readyTimer = null;
  }

  function clearReconnectTimer() {
    if (reconnectTimer != null) window.clearTimeout(reconnectTimer);
    reconnectTimer = null;
  }

  function markFallback(reason: "timeout" | "error" | "close") {
    if (fellBack && mode === "http") return;
    if (
      reason === "timeout" &&
      socket &&
      (socket.readyState === WebSocket.CONNECTING || socket.readyState === WebSocket.OPEN) &&
      !ready
    ) {
      const stale = socket;
      socket = null;
      try {
        stale.close(4000, "auth timeout");
      } catch {
        /* ignore */
      }
      if (!closedByClient) {
        scheduleReconnect();
      }
    }
    mode = "http";
    fellBack = true;
    handlers.onState?.("fallback");
  }

  function sendAuthFrame(sock: WebSocket, token: string | null | undefined) {
    if (socket !== sock || closedByClient || sock.readyState !== WebSocket.OPEN) return;
    const resolved = String(token || "").trim();
    if (!resolved) {
      markFallback("error");
      try {
        sock.close(4001, "missing access token");
      } catch {
        /* ignore */
      }
      return;
    }
    sock.send(
      JSON.stringify({
        type: "auth",
        access_token: resolved,
      }),
    );
  }

  function bindSocket(sock: WebSocket) {
    clearReadyTimer();
    readyTimer = window.setTimeout(() => {
      if (socket !== sock || closedByClient) return;
      if (!ready) markFallback("timeout");
    }, WS_READY_TIMEOUT_MS);

    sock.addEventListener("open", () => {
      if (socket !== sock || closedByClient) return;
      sock.binaryType = "arraybuffer";
      if (handlers.getAccessToken) {
        try {
          const maybeToken = handlers.getAccessToken();
          if (maybeToken && typeof (maybeToken as Promise<string | null>).then === "function") {
            void (maybeToken as Promise<string | null>)
              .then((fresh) => sendAuthFrame(sock, fresh ?? session.access_token))
              .catch(() => sendAuthFrame(sock, session.access_token));
            return;
          }
          sendAuthFrame(sock, (maybeToken as string | null) ?? session.access_token);
          return;
        } catch {
          sendAuthFrame(sock, session.access_token);
          return;
        }
      }
      sendAuthFrame(sock, session.access_token);
    });
    sock.addEventListener("message", (event) => {
      if (socket !== sock || closedByClient) return;
      if (event.data instanceof ArrayBuffer) {
        void handlers.onMessage({
          channel: "media",
          name: "frame",
          binary: event.data,
        });
        return;
      }
      if (typeof Blob !== "undefined" && event.data instanceof Blob) {
        void event.data.arrayBuffer().then((buf) => {
          if (socket !== sock || closedByClient) return;
          void handlers.onMessage({
            channel: "media",
            name: "frame",
            binary: buf,
          });
        });
        return;
      }
      try {
        const parsed = JSON.parse(String(event.data || "{}"));
        if (!parsed || typeof parsed !== "object") return;
        const message = parsed as Record<string, unknown>;
        if (!ready && message.name === "transport.ready") {
          ready = true;
          mode = "ws";
          fellBack = false;
          reconnectAttempt = 0;
          clearReadyTimer();
          handlers.onState?.("open");
        }
        void handlers.onMessage(message);
      } catch {
        /* ignore non-json */
      }
    });
    sock.addEventListener("close", () => {
      if (socket !== sock) return;
      socket = null;
      mode = "http";
      ready = false;
      clearReadyTimer();
      if (!closedByClient) {
        markFallback("close");
        scheduleReconnect();
      }
    });
    sock.addEventListener("error", () => {
      if (socket !== sock || closedByClient) return;
      markFallback("error");
    });
  }

  function scheduleReconnect() {
    if (closedByClient || reconnectTimer != null) return;
    const delay = Math.min(
      WS_RECONNECT_BASE_MS * 2 ** reconnectAttempt,
      WS_RECONNECT_MAX_MS,
    );
    reconnectAttempt += 1;
    reconnectTimer = window.setTimeout(() => {
      reconnectTimer = null;
      if (closedByClient) return;
      handlers.onState?.("connecting");
      connectOnce();
    }, delay);
  }

  function connectOnce() {
    if (closedByClient) return;
    const prev = socket;
    socket = null;
    if (prev) {
      try {
        prev.close(1000, "replaced");
      } catch {
        /* ignore */
      }
    }
    try {
      const next = new WebSocket(
        remoteWebSocketUrl(session.transport.websocket_path, params),
      );
      socket = next;
      next.binaryType = "arraybuffer";
      bindSocket(next);
    } catch {
      markFallback("error");
      scheduleReconnect();
    }
  }

  const transport: RemoteTransport = {
    get mode() {
      return mode;
    },
    send(message) {
      if (!socket || socket.readyState !== WebSocket.OPEN || !ready) return false;
      socket.send(JSON.stringify(message));
      return true;
    },
    close() {
      closedByClient = true;
      clearReadyTimer();
      clearReconnectTimer();
      const prev = socket;
      socket = null;
      prev?.close(1000, "client close");
      ready = false;
      mode = "http";
      handlers.onState?.("closed");
    },
  };

  if (
    session.transport.signaling !== "ws" ||
    !session.transport.websocket_path ||
    (!session.access_token && !handlers.getAccessToken)
  ) {
    handlers.onState?.("fallback");
    return transport;
  }

  handlers.onState?.("connecting");
  connectOnce();
  return transport;
}
