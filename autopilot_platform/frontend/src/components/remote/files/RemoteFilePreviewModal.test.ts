import { afterEach, describe, expect, it, vi } from "vitest";
import { flushPromises, mount } from "@vue/test-utils";
import RemoteFilePreviewModal, {
  type RemoteFilePreviewTarget,
} from "./RemoteFilePreviewModal.vue";

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

afterEach(() => {
  vi.restoreAllMocks();
});

describe("RemoteFilePreviewModal (FE-M5)", () => {
  it("discards stale async preview responses and revokes previous ObjectURLs", async () => {
    let urlCounter = 0;
    const createSpy = vi
      .spyOn(URL, "createObjectURL")
      .mockImplementation(() => `blob:preview-${++urlCounter}`);
    const revokeSpy = vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => {});

    const first = deferred<Blob>();
    const second = deferred<Blob>();
    const fetchPreviewBlob = vi.fn((target: RemoteFilePreviewTarget) =>
      target.path === "/a.png" ? first.promise : second.promise,
    );

    const wrapper = mount(RemoteFilePreviewModal, {
      props: {
        open: true,
        target: { name: "a.png", path: "/a.png" },
        fetchPreviewBlob,
      },
      global: { stubs: { Teleport: true } },
    });

    // Switch target before first request completes
    await wrapper.setProps({ target: { name: "b.png", path: "/b.png" } });

    // Second request finishes first
    second.resolve(new Blob(["second"], { type: "image/png" }));
    await flushPromises();

    expect(createSpy).toHaveBeenCalledTimes(1);
    expect(wrapper.find("img").attributes("src")).toBe("blob:preview-1");

    // Stale first request finishes late: must be ignored and must not create/leak an ObjectURL
    first.resolve(new Blob(["first"], { type: "image/png" }));
    await flushPromises();

    expect(createSpy).toHaveBeenCalledTimes(1);
    expect(wrapper.find("img").attributes("src")).toBe("blob:preview-1");

    // Switching to a third image revokes blob:preview-1 before setting blob:preview-2
    fetchPreviewBlob.mockResolvedValueOnce(new Blob(["third"], { type: "image/png" }));
    await wrapper.setProps({ target: { name: "c.png", path: "/c.png" } });
    await flushPromises();

    expect(revokeSpy).toHaveBeenCalledWith("blob:preview-1");
    expect(wrapper.find("img").attributes("src")).toBe("blob:preview-2");

    // Unmounting revokes the active ObjectURL
    wrapper.unmount();
    expect(revokeSpy).toHaveBeenCalledWith("blob:preview-2");
  });

  it("revokes active ObjectURL when modal closes", async () => {
    vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:close-test");
    const revokeSpy = vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => {});

    const wrapper = mount(RemoteFilePreviewModal, {
      props: {
        open: true,
        target: { name: "pic.png", path: "/pic.png" },
        fetchPreviewBlob: async () => new Blob(["img"], { type: "image/png" }),
      },
      global: { stubs: { Teleport: true } },
    });
    await flushPromises();

    expect(wrapper.find("img").attributes("src")).toBe("blob:close-test");
    await wrapper.setProps({ open: false });
    await flushPromises();

    expect(revokeSpy).toHaveBeenCalledWith("blob:close-test");
    wrapper.unmount();
  });
});
