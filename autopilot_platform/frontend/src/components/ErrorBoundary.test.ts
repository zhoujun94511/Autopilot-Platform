import { describe, expect, it, vi } from "vitest";
import { defineComponent, h, nextTick, ref } from "vue";
import { flushPromises, mount } from "@vue/test-utils";
import ErrorBoundary from "./ErrorBoundary.vue";

describe("ErrorBoundary", () => {
  it("renders slot content normally when no error occurs", () => {
    const wrapper = mount(ErrorBoundary, {
      slots: {
        default: () => h("div", { class: "healthy-child" }, "All good"),
      },
    });

    expect(wrapper.find(".healthy-child").text()).toBe("All good");
    expect(wrapper.find(".ap-error-boundary").exists()).toBe(false);
  });

  it("catches child component errors and recovers on retry click", async () => {
    const consoleSpy = vi.spyOn(console, "error").mockImplementation(() => {});
    const shouldThrow = ref(true);
    let mountCount = 0;

    const FlakyChild = defineComponent({
      name: "FlakyChild",
      setup() {
        mountCount += 1;
        if (shouldThrow.value) {
          throw new Error("Simulated render boom");
        }
        return () => h("div", { class: "recovered-child" }, `Recovered #${mountCount}`);
      },
    });

    const wrapper = mount(ErrorBoundary, {
      slots: {
        default: () => h(FlakyChild),
      },
    });

    await flushPromises();
    await nextTick();

    expect(wrapper.find(".ap-error-boundary").exists()).toBe(true);
    expect(wrapper.text()).toContain("Simulated render boom");
    expect(wrapper.text()).toContain("重试渲染");
    expect(wrapper.text()).toContain("刷新页面");

    shouldThrow.value = false;
    await wrapper.get('[data-testid="error-boundary-retry"]').trigger("click");
    await nextTick();

    expect(wrapper.find(".ap-error-boundary").exists()).toBe(false);
    expect(wrapper.find(".recovered-child").text()).toBe("Recovered #2");
    consoleSpy.mockRestore();
  });

  it("clears captured error when resetKey changes", async () => {
    const consoleSpy = vi.spyOn(console, "error").mockImplementation(() => {});
    const shouldThrow = ref(true);

    const ConditionalChild = defineComponent({
      name: "ConditionalChild",
      setup() {
        if (shouldThrow.value) {
          throw new Error("Tab crash");
        }
        return () => h("div", { class: "next-tab" }, "Healthy tab");
      },
    });

    const wrapper = mount(ErrorBoundary, {
      props: { resetKey: "tab-a" },
      slots: {
        default: () => h(ConditionalChild),
      },
    });

    await flushPromises();
    await nextTick();
    expect(wrapper.find(".ap-error-boundary").exists()).toBe(true);

    shouldThrow.value = false;
    await wrapper.setProps({ resetKey: "tab-b" });
    await nextTick();

    expect(wrapper.find(".ap-error-boundary").exists()).toBe(false);
    expect(wrapper.find(".next-tab").text()).toBe("Healthy tab");
    consoleSpy.mockRestore();
  });
});
