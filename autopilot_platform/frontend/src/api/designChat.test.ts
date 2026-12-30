import { describe, expect, it } from "vitest";
import { consumeChatSse, type ChatStreamEvent } from "./designChat";

function makeRes(chunks: string[]) {
  const enc = new TextEncoder();
  let i = 0;
  let cancelled = false;
  const stream = new ReadableStream<Uint8Array>({
    pull(c) {
      if (i < chunks.length) c.enqueue(enc.encode(chunks[i++]));
      else c.close();
    },
    cancel() {
      cancelled = true;
    },
  });
  return { res: new Response(stream), wasCancelled: () => cancelled };
}

describe("consumeChatSse", () => {
  it("propagates errors thrown for error events (sync)", async () => {
    const { res } = makeRes(['data: {"type":"error","message":"boom"}\n\n']);
    await expect(
      consumeChatSse(res, (ev) => {
        if (ev.type === "error") throw new Error(ev.message);
      }),
    ).rejects.toThrow("boom");
  });

  it("propagates async callback rejections", async () => {
    const { res } = makeRes(['data: {"type":"error","message":"async-boom"}\n\n']);
    await expect(
      consumeChatSse(res, async (ev) => {
        if (ev.type === "error") throw new Error(ev.message);
      }),
    ).rejects.toThrow("async-boom");
  });

  it("cancels the reader on error", async () => {
    const { res, wasCancelled } = makeRes([
      'data: {"type":"error","message":"x"}\n\n',
      'data: {"type":"chunk","content":"never"}\n\n',
    ]);
    await expect(
      consumeChatSse(res, () => {
        throw new Error("stop");
      }),
    ).rejects.toThrow("stop");
    expect(wasCancelled()).toBe(true);
  });

  it("handles CRLF separators split across chunks", async () => {
    const { res } = makeRes([
      'data: {"type":"chunk","content":"a"}\r\n\r',
      '\ndata: {"type":"end","full_response":"ab"}\r\n\r\n',
    ]);
    const got: ChatStreamEvent[] = [];
    await consumeChatSse(res, (ev) => {
      got.push(ev);
    });
    expect(got.map((e) => e.type)).toEqual(["chunk", "end"]);
    expect(got[1].full_response).toBe("ab");
  });

  it("joins multi-line data fields and skips malformed JSON", async () => {
    const { res } = makeRes([
      'data: {"type":"chunk",\ndata: "content":"hi"}\n\n',
      "data: {not json}\n\n",
      'event: action\ndata: {"plan":{}}\n\n',
    ]);
    const got: ChatStreamEvent[] = [];
    await consumeChatSse(res, (ev) => {
      got.push(ev);
    });
    expect(got).toHaveLength(2);
    expect(got[0].content).toBe("hi");
    expect(got[1].type).toBe("action");
  });
});
