import {
  computed,
  ref,
  toValue,
  watch,
  type MaybeRefOrGetter,
  type Ref,
} from "vue";

export interface UseVirtualLinesOptions<T> {
  items: MaybeRefOrGetter<readonly T[]>;
  containerRef?: Ref<HTMLElement | null>;
  rowHeight?: MaybeRefOrGetter<number>;
  overscan?: number;
  defaultViewportHeight?: number;
}

export function useVirtualLines<T>(options: UseVirtualLinesOptions<T>) {
  const containerRef = options.containerRef ?? ref<HTMLElement | null>(null);
  const overscan = Math.max(0, Math.floor(options.overscan ?? 10));
  const rowHeight = computed(() => {
    const value = Number(toValue(options.rowHeight ?? 20));
    return Number.isFinite(value) && value > 0 ? value : 20;
  });

  const scrollTop = ref(0);
  const viewportHeight = ref(
    Math.max(0, options.defaultViewportHeight ?? 400),
  );

  const totalCount = computed(() => toValue(options.items).length);
  const totalHeight = computed(() => totalCount.value * rowHeight.value);

  const startIndex = computed(() => {
    if (totalCount.value === 0) return 0;
    const rawStart = Math.floor(Math.max(0, scrollTop.value) / rowHeight.value);
    return Math.max(0, Math.min(totalCount.value, rawStart - overscan));
  });

  const endIndex = computed(() => {
    if (totalCount.value === 0) return 0;
    const rawStart = Math.floor(Math.max(0, scrollTop.value) / rowHeight.value);
    const visibleCount = Math.max(
      1,
      Math.ceil(Math.max(0, viewportHeight.value) / rowHeight.value),
    );
    return Math.min(totalCount.value, rawStart + visibleCount + overscan);
  });

  const visibleItems = computed<T[]>(() => {
    const list = toValue(options.items);
    if (list.length === 0) return [];
    return list.slice(startIndex.value, endIndex.value);
  });

  const topSpacerHeight = computed(() => startIndex.value * rowHeight.value);

  const bottomSpacerHeight = computed(() =>
    Math.max(0, (totalCount.value - endIndex.value) * rowHeight.value),
  );

  function measureViewport() {
    const el = containerRef.value;
    if (el && el.clientHeight > 0) {
      viewportHeight.value = el.clientHeight;
    }
  }

  function onScroll() {
    const el = containerRef.value;
    if (!el) return;
    if (el.clientHeight > 0 && el.clientHeight !== viewportHeight.value) {
      viewportHeight.value = el.clientHeight;
    }
    scrollTop.value = Math.max(0, el.scrollTop);
  }

  function scrollToBottom() {
    measureViewport();
    const maxScroll = Math.max(0, totalHeight.value - viewportHeight.value);
    const el = containerRef.value;
    if (el) {
      const target = Math.max(el.scrollHeight, totalHeight.value);
      el.scrollTop = target;
      scrollTop.value = el.scrollTop > 0 ? el.scrollTop : maxScroll;
    } else {
      scrollTop.value = maxScroll;
    }
  }

  watch(totalHeight, (nextHeight) => {
    const maxScroll = Math.max(0, nextHeight - viewportHeight.value);
    if (scrollTop.value > maxScroll) {
      scrollTop.value = maxScroll;
      const el = containerRef.value;
      if (el) el.scrollTop = maxScroll;
    }
  });

  watch(
    containerRef,
    (el, _prev, onCleanup) => {
      if (!el) return;
      measureViewport();
      if (typeof ResizeObserver === "undefined") return;
      const observer = new ResizeObserver(() => {
        measureViewport();
      });
      observer.observe(el);
      onCleanup(() => observer.disconnect());
    },
    { immediate: true },
  );

  return {
    scrollTop,
    viewportHeight,
    rowHeight,
    overscan,
    totalCount,
    totalHeight,
    startIndex,
    endIndex,
    visibleItems,
    topSpacerHeight,
    bottomSpacerHeight,
    onScroll,
    measureViewport,
    scrollToBottom,
  };
}
