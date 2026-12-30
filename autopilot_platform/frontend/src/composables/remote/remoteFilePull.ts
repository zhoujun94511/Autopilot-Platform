import {
  captureRemoteCommandSignal,
  dispatchRemoteCommand,
  sendRemoteCommand,
  subscribeRemoteCommands,
  type RemoteCommandMessage,
} from "./useRemoteCommands";
import {
  filePreviewKind,
  previewBlockReason,
  previewMimeType,
  previewSizeLimit,
  TEXT_PREVIEW_LIMIT,
} from "./files/filePreviewKind";
import { formatFileSize } from "./files/formatFileSize";
import type { RemoteFileEntry } from "./useRemoteFiles";

/** 默认单次远控文件拉取上限（100 MiB），避免无上限下载导致浏览器内存溢出。 */
export const DEFAULT_MAX_PULL_BYTES = 100 * 1024 * 1024;

export class RemoteFilePullTooLargeError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "RemoteFilePullTooLargeError";
  }
}

export type CollectPullBlobOptions = {
  maxBytes?: number;
  mimeType?: string;
  onCancel?: (requestId: string) => void | Promise<void>;
};

export async function collectPullBlob(
  remotePath: string,
  app = "",
  maxBytes: number = DEFAULT_MAX_PULL_BYTES,
  mimeType?: string,
  options?: Pick<CollectPullBlobOptions, "onCancel">,
): Promise<Blob> {
  const requestId = crypto.randomUUID();
  const chunks = new Map<number, Uint8Array>();
  let totalBytes = 0;
  let oversizeError: Error | null = null;
  const parentSignal = captureRemoteCommandSignal();
  const pullAbort = new AbortController();
  const onParentAbort = () => pullAbort.abort(parentSignal.reason);
  if (parentSignal.aborted) {
    pullAbort.abort(parentSignal.reason);
  } else {
    parentSignal.addEventListener("abort", onParentAbort, { once: true });
  }

  const cancelOversizeTransfer = () => {
    try {
      const cbResult = options?.onCancel?.(requestId);
      if (cbResult && typeof (cbResult as Promise<void>).catch === "function") {
        void (cbResult as Promise<void>).catch(() => undefined);
      }
    } catch {
      /* ignore */
    }
    void dispatchRemoteCommand({
      t: "file.cancel",
      id: requestId,
      request_id: requestId,
    }).catch(() => undefined);
  };

  const stop = subscribeRemoteCommands((message: RemoteCommandMessage) => {
    if (String(message.request_id || "") !== requestId) return;
    if (oversizeError) return;
    if (message.t === "file.pull.chunk") {
      const seq = Number(message.seq || 0);
      if (chunks.has(seq)) return;
      const raw = atob(String(message.data || ""));
      const bytes = Uint8Array.from(raw, (char) => char.charCodeAt(0));
      const nextTotal = totalBytes + bytes.length;
      if (maxBytes != null && nextTotal > maxBytes) {
        oversizeError = new RemoteFilePullTooLargeError(
          `文件过大（已超过 ${formatFileSize(maxBytes)}），请下载后查看`,
        );
        cancelOversizeTransfer();
        pullAbort.abort(oversizeError);
        return;
      }
      totalBytes = nextTotal;
      chunks.set(seq, bytes);
    }
  });
  try {
    const result = await sendRemoteCommand(
      {
        t: "file.pull",
        id: requestId,
        request_id: requestId,
        path: remotePath,
        app,
      },
      10 * 60_000,
      pullAbort.signal,
    );
    if (oversizeError) throw oversizeError;

    const resultType = String(result.t || result.type || "");
    if (
      result.ok === false ||
      resultType === "error" ||
      resultType.endsWith(".error") ||
      (typeof result.error === "string" && result.error.trim().length > 0)
    ) {
      throw new Error(String(result.error || result.message || "远控文件拉取失败"));
    }

    if (result.total_chunks != null) {
      const expectedChunks = Number(result.total_chunks);
      if (Number.isFinite(expectedChunks) && expectedChunks >= 0 && chunks.size !== expectedChunks) {
        throw new Error(
          `文件分块不完整（收到 ${chunks.size}/${expectedChunks} 块）`,
        );
      }
    }

    if (result.expected_size != null) {
      const expectedSize = Number(result.expected_size);
      if (Number.isFinite(expectedSize) && expectedSize >= 0 && totalBytes !== expectedSize) {
        throw new Error(
          `文件大小不匹配（收到 ${totalBytes} 字节，预期 ${expectedSize} 字节）`,
        );
      }
    }

    const binaryParts = [...chunks.entries()]
      .sort(([left], [right]) => left - right)
      .map(([, value]) => value);
    return new Blob(binaryParts, mimeType ? { type: mimeType } : undefined);
  } catch (err) {
    if (oversizeError) throw oversizeError;
    throw err;
  } finally {
    stop();
    parentSignal.removeEventListener("abort", onParentAbort);
  }
}

export async function statRemoteFileEntry(
  path: string,
  app = "",
): Promise<RemoteFileEntry | null> {
  try {
    const result = await sendRemoteCommand({ t: "file.stat", path, app });
    const entry = result.entry;
    if (entry && typeof entry === "object" && !Array.isArray(entry)) {
      return entry as RemoteFileEntry;
    }
  } catch {
    /* iOS 等平台可能不支持 file.stat */
  }
  return null;
}

export async function pullRemoteFileBlob(
  remotePath: string,
  filename: string,
  options?: { size?: number; app?: string },
): Promise<Blob> {
  const blocked = previewBlockReason(filename);
  if (blocked) throw new Error(blocked);

  const kind = filePreviewKind(filename);
  if (!kind) throw new Error("此类型不支持内联预览");

  const limit = previewSizeLimit(kind);
  let size = options?.size;
  if (size == null) {
    const entry = await statRemoteFileEntry(remotePath, options?.app);
    size = entry?.size;
  }
  if (size != null && size > limit) {
    throw new Error(`文件过大（${formatFileSize(size)}），请下载后查看`);
  }

  const mimeType = previewMimeType(filename, kind);
  const blob = await collectPullBlob(remotePath, options?.app ?? "", limit, mimeType);

  if (kind === "text" && blob.size > TEXT_PREVIEW_LIMIT) {
    throw new RemoteFilePullTooLargeError(
      `文件过大（${formatFileSize(blob.size)}），请下载后查看`,
    );
  }
  if (kind !== "text" && blob.size > limit) {
    throw new RemoteFilePullTooLargeError(
      `文件过大（${formatFileSize(blob.size)}），请下载后查看`,
    );
  }
  return blob;
}

export async function pullRemoteFileBlobRaw(
  remotePath: string,
  app = "",
  maxBytes: number = DEFAULT_MAX_PULL_BYTES,
  options?: Pick<CollectPullBlobOptions, "onCancel">,
): Promise<Blob> {
  return collectPullBlob(remotePath, app, maxBytes, undefined, options);
}
