import { describe, expect, it } from "vitest";
import { nextTick, ref } from "vue";
import { useVirtualLines } from "./useVirtualLines";

describe("useVirtualLines", () => {
  it("handles empty list (0 lines) cleanly", () => {
    const items = ref<string[]>([]);
    const vl = useVirtualLines({
      items,
      rowHeight: 20,
      overscan: 5,
      defaultViewportHeight: 200,
    });

    expect(vl.totalCount.value).toBe(0);
    expect(vl.totalHeight.value).toBe(0);
    expect(vl.startIndex.value).toBe(0);
    expect(vl.endIndex.value).toBe(0);
    expect(vl.visibleItems.value).toEqual([]);
    expect(vl.topSpacerHeight.value).toBe(0);
    expect(vl.bottomSpacerHeight.value).toBe(0);

    vl.scrollToBottom();
    expect(vl.scrollTop.value).toBe(0);
    expect(vl.visibleItems.value).toEqual([]);
  });

  it("slices 10,000 lines with accurate overscan and spacer heights", () => {
    const items = ref(Array.from({ length: 10_000 }, (_, i) => `line-${i}`));
    const vl = useVirtualLines({
      items,
      rowHeight: 20,
      overscan: 5,
      defaultViewportHeight: 200, // 10 visible rows
    });

    // At top (scrollTop = 0): rawStart=0, visible=10, overscan=5 -> [0, 15)
    expect(vl.startIndex.value).toBe(0);
    expect(vl.endIndex.value).toBe(15);
    expect(vl.visibleItems.value).toHaveLength(15);
    expect(vl.visibleItems.value[0]).toBe("line-0");
    expect(vl.visibleItems.value[14]).toBe("line-14");
    expect(vl.topSpacerHeight.value).toBe(0);
    expect(vl.bottomSpacerHeight.value).toBe((10_000 - 15) * 20);

    // Middle scroll (row 5000 -> scrollTop = 100_000): [4995, 5015)
    vl.scrollTop.value = 5000 * 20;
    expect(vl.startIndex.value).toBe(4995);
    expect(vl.endIndex.value).toBe(5015);
    expect(vl.visibleItems.value).toHaveLength(20);
    expect(vl.visibleItems.value[0]).toBe("line-4995");
    expect(vl.visibleItems.value[19]).toBe("line-5014");
    expect(vl.topSpacerHeight.value).toBe(4995 * 20);
    expect(vl.bottomSpacerHeight.value).toBe((10_000 - 5015) * 20);

    // Total height invariant
    expect(
      vl.topSpacerHeight.value +
        vl.visibleItems.value.length * vl.rowHeight.value +
        vl.bottomSpacerHeight.value,
    ).toBe(10_000 * 20);

    // Bottom scroll via scrollToBottom()
    vl.scrollToBottom();
    expect(vl.scrollTop.value).toBe(10_000 * 20 - 200);
    expect(vl.endIndex.value).toBe(10_000);
    expect(vl.startIndex.value).toBe(9985);
    expect(vl.visibleItems.value.at(-1)).toBe("line-9999");
    expect(vl.bottomSpacerHeight.value).toBe(0);
  });

  it("syncs scrollTop and viewportHeight from container element onScroll", () => {
    const items = ref(Array.from({ length: 500 }, (_, i) => `row-${i}`));
    const container = document.createElement("div");
    Object.defineProperty(container, "clientHeight", { value: 100, configurable: true });
    container.scrollTop = 400; // row 20
    const containerRef = ref<HTMLElement | null>(container);

    const vl = useVirtualLines({
      items,
      containerRef,
      rowHeight: 20,
      overscan: 2,
      defaultViewportHeight: 200,
    });

    vl.onScroll();
    expect(vl.viewportHeight.value).toBe(100); // 5 visible rows
    expect(vl.scrollTop.value).toBe(400);
    expect(vl.startIndex.value).toBe(18);
    expect(vl.endIndex.value).toBe(27);
    expect(vl.visibleItems.value[0]).toBe("row-18");
  });

  it("clamps scrollTop when items shrink", async () => {
    const items = ref(Array.from({ length: 1000 }, (_, i) => `row-${i}`));
    const vl = useVirtualLines({
      items,
      rowHeight: 20,
      overscan: 4,
      defaultViewportHeight: 200,
    });

    vl.scrollToBottom();
    expect(vl.scrollTop.value).toBe(1000 * 20 - 200);

    items.value = ["only-one"];
    await nextTick();

    expect(vl.scrollTop.value).toBe(0);
    expect(vl.startIndex.value).toBe(0);
    expect(vl.endIndex.value).toBe(1);
    expect(vl.visibleItems.value).toEqual(["only-one"]);
  });
});
