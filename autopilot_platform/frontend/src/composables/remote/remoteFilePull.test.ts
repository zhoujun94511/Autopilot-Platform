import { afterEach, describe, expect, it, vi } from "vitest";
import {
  configureRemoteCommandSender,
  emitRemoteCommandMessage,
  type RemoteCommandMessage,
} from "./useRemoteCommands";
import {
  collectPullBlob,
  DEFAULT_MAX_PULL_BYTES,
  pullRemoteFileBlobRaw,
  RemoteFilePullTooLargeError,
} from "./remoteFilePull";

afterEach(() => {
  configureRemoteCommandSender(null);
  vi.restoreAllMocks();
});

function toBase64(text: string): string {
  return btoa(text);
}

describe("remoteFilePull (FE-M2, FE-M3, FE-M4)", () => {
  it("exports a positive DEFAULT_MAX_PULL_BYTES cap", () => {
    expect(DEFAULT_MAX_PULL_BYTES).toBeGreaterThan(0);
    expect(DEFAULT_MAX_PULL_BYTES).toBeLessThanOrEqual(200 * 1024 * 1024);
  });

  it("rejects when runner replies with file.pull.error", async () => {
    configureRemoteCommandSender((msg) => {
      if (msg.t === "file.pull") {
        queueMicrotask(() => {
          emitRemoteCommandMessage({
            t: "file.pull.error",
            request_id: msg.request_id,
            error: "File not readable",
          });
        });
      }
      return true;
    });

    await expect(pullRemoteFileBlobRaw("/sdcard/secret.txt")).rejects.toThrow(
      "File not readable",
    );
  });

  it("throws when terminal reply reports mismatched total_chunks or expected_size", async () => {
    configureRemoteCommandSender((msg) => {
      if (msg.t === "file.pull") {
        queueMicrotask(() => {
          emitRemoteCommandMessage({
            t: "file.pull.chunk",
            request_id: msg.request_id,
            seq: 0,
            data: toBase64("abc"),
          });
          emitRemoteCommandMessage({
            t: "file.pull.done",
            request_id: msg.request_id,
            total_chunks: 2,
          });
        });
      }
      return true;
    });
    await expect(pullRemoteFileBlobRaw("/sdcard/partial.txt")).rejects.toThrow(
      "文件分块不完整",
    );

    configureRemoteCommandSender((msg) => {
      if (msg.t === "file.pull") {
        queueMicrotask(() => {
          emitRemoteCommandMessage({
            t: "file.pull.chunk",
            request_id: msg.request_id,
            seq: 0,
            data: toBase64("abc"),
          });
          emitRemoteCommandMessage({
            t: "file.pull.done",
            request_id: msg.request_id,
            total_chunks: 1,
            expected_size: 10,
          });
        });
      }
      return true;
    });
    await expect(pullRemoteFileBlobRaw("/sdcard/truncated.txt")).rejects.toThrow(
      "文件大小不匹配",
    );
  });

  it("deduplicates repeated seq chunks before accumulating totalBytes", async () => {
    configureRemoteCommandSender((msg) => {
      if (msg.t === "file.pull") {
        queueMicrotask(() => {
          // 4-byte chunk retransmitted 3 times; maxBytes is 6 bytes.
          // Without seq deduplication, 4 * 3 = 12 > 6 would falsely fail.
          for (let i = 0; i < 3; i += 1) {
            emitRemoteCommandMessage({
              t: "file.pull.chunk",
              request_id: msg.request_id,
              seq: 0,
              data: toBase64("abcd"),
            });
          }
          emitRemoteCommandMessage({
            t: "file.pull.chunk",
            request_id: msg.request_id,
            seq: 1,
            data: toBase64("ef"),
          });
          emitRemoteCommandMessage({
            t: "file.pull.done",
            request_id: msg.request_id,
            total_chunks: 2,
            expected_size: 6,
          });
        });
      }
      return true;
    });

    const blob = await collectPullBlob("/sdcard/dup.txt", "", 6);
    expect(blob.size).toBe(6);
    expect(await blob.text()).toBe("abcdef");
  });

  it("aborts immediately and sends cancel when stream exceeds maxBytes", async () => {
    const sent: RemoteCommandMessage[] = [];
    const onCancel = vi.fn();

    configureRemoteCommandSender((msg) => {
      sent.push(msg);
      if (msg.t === "file.pull") {
        queueMicrotask(() => {
          emitRemoteCommandMessage({
            t: "file.pull.chunk",
            request_id: msg.request_id,
            seq: 0,
            data: toBase64("12345"),
          });
          emitRemoteCommandMessage({
            t: "file.pull.chunk",
            request_id: msg.request_id,
            seq: 1,
            data: toBase64("67890"),
          });
          // Intentionally never emit file.pull.done: must abort immediately!
        });
      }
      return true;
    });

    await expect(
      pullRemoteFileBlobRaw("/sdcard/huge.bin", "", 8, { onCancel }),
    ).rejects.toBeInstanceOf(RemoteFilePullTooLargeError);

    expect(onCancel).toHaveBeenCalledOnce();
    expect(sent.some((m) => m.t === "file.cancel")).toBe(true);
  });
});
