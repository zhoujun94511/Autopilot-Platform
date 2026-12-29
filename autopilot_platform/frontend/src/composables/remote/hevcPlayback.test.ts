import { afterEach, describe, expect, it, vi } from "vitest";
import { HevcCanvasPlayer } from "./hevcPlayback";

class FakeVideoDecoder {
  static isConfigSupported = vi.fn();
  static instances: FakeVideoDecoder[] = [];
  state = "unconfigured";
  decodeQueueSize = 0;
  configuredWith: VideoDecoderConfig | null = null;
  closed = false;
  outputCb: (frame: VideoFrame) => void;
  errorCb: (err: DOMException) => void;

  constructor(init: { output: (frame: VideoFrame) => void; error: (err: DOMException) => void }) {
    this.outputCb = init.output;
    this.errorCb = init.error;
    FakeVideoDecoder.instances.push(this);
  }

  configure(config: VideoDecoderConfig) {
    this.configuredWith = config;
    this.state = "configured";
  }

  decode() {}

  close() {
    this.closed = true;
    this.state = "closed";
  }
}

afterEach(() => {
  FakeVideoDecoder.instances = [];
  FakeVideoDecoder.isConfigSupported.mockReset();
  vi.unstubAllGlobals();
});

describe("HevcCanvasPlayer", () => {
  it("always closes VideoFrame even when canvas drawImage throws", async () => {
    FakeVideoDecoder.isConfigSupported.mockResolvedValue({ supported: true });
    vi.stubGlobal("VideoDecoder", FakeVideoDecoder as unknown as typeof VideoDecoder);

    const fakeCanvas = {
      width: 0,
      height: 0,
      getContext: () => ({
        drawImage: () => {
          throw new Error("drawImage failure");
        },
      }),
    } as unknown as HTMLCanvasElement;

    const player = new HevcCanvasPlayer({
      canvas: () => fakeCanvas,
      onFrame: vi.fn(),
      onUnsupported: vi.fn(),
      onKeyframe: vi.fn(),
    });

    await player.pushConfig("hev1.1.6.L150.B0", new Uint8Array([1, 2, 3]));
    const decoder = FakeVideoDecoder.instances[0];
    const closeSpy = vi.fn();
    const fakeFrame = {
      displayWidth: 390,
      displayHeight: 844,
      close: closeSpy,
    } as unknown as VideoFrame;

    expect(() => decoder.outputCb(fakeFrame)).toThrow("drawImage failure");
    expect(closeSpy).toHaveBeenCalledOnce();
  });

  it("ignores stale pushConfig resolutions when a newer pushConfig supersedes it", async () => {
    let resolveFirst!: (v: { supported: boolean }) => void;
    let resolveSecond!: (v: { supported: boolean }) => void;
    FakeVideoDecoder.isConfigSupported
      .mockReturnValueOnce(new Promise((r) => { resolveFirst = r; }))
      .mockReturnValueOnce(new Promise((r) => { resolveSecond = r; }));
    vi.stubGlobal("VideoDecoder", FakeVideoDecoder as unknown as typeof VideoDecoder);

    const onUnsupported = vi.fn();
    const player = new HevcCanvasPlayer({
      canvas: () => null,
      onFrame: vi.fn(),
      onUnsupported,
      onKeyframe: vi.fn(),
    });

    const first = player.pushConfig("hev1.old", new Uint8Array([1]));
    const second = player.pushConfig("hev1.new", new Uint8Array([2]));

    resolveSecond({ supported: true });
    await second;
    expect(FakeVideoDecoder.instances).toHaveLength(1);
    expect(FakeVideoDecoder.instances[0].configuredWith?.codec).toBe("hev1.new");

    // Stale first promise resolves later as unsupported: must be ignored!
    resolveFirst({ supported: false });
    await first;
    expect(onUnsupported).not.toHaveBeenCalled();
    expect(FakeVideoDecoder.instances).toHaveLength(1);
    expect(FakeVideoDecoder.instances[0].closed).toBe(false);
  });
});
