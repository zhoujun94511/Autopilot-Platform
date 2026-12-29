import { mount } from "@vue/test-utils";
import { describe, expect, it } from "vitest";
import type { LogicalCase } from "../../api/designCases";
import CaseEditDrawer from "./CaseEditDrawer.vue";

describe("编辑意图用例", () => {
  it("通过编辑表单关联业务期望，并在保存时保留通道、平台及参数", async () => {
    const expected = "响应包含订单编号";
    const item: LogicalCase = {
      logical_case_id: "lc", case_key: "ORDER", project_id: "shop", title: "创建订单",
      review_status: "APPROVED", automation_status: "PENDING_VERIFY", automatability: "UNKNOWN",
      priority: "P2", logical_steps: [], expected_results: [expected],
      intent_steps: [{ id: "s1", action: "assert", channel: "http", platform_hint: "web",
        target: "$.order_id", value: "not_empty", text: "检查响应" }],
      expectation_coverage: [{ expected_result: expected, status: "manual", step_id: "", target: "" }],
    };
    // jsdom has no layout engine. Only the drop-down's scroll animation needs a stub.
    const scroll = Object.getOwnPropertyDescriptor(HTMLElement.prototype, "scrollIntoView");
    Object.defineProperty(HTMLElement.prototype, "scrollIntoView", { configurable: true, value() {} });
    const wrapper = mount(CaseEditDrawer, {
      props: { item }, global: { stubs: { teleport: true } },
    });
    try {
      expect(wrapper.text()).toContain("待人工核验");
      await wrapper.get('[role="combobox"][aria-label="核验期望"]').trigger("click");
      const option = wrapper.findAll('[role="option"]').find((node) => node.text() === expected);
      expect(option).toBeDefined();
      await option!.trigger("click");
      const description = wrapper.get('input[aria-label="步骤 1 的描述"]');
      await description.setValue("");
      await wrapper.get("form").trigger("submit");
      expect(wrapper.emitted("save")).toBeUndefined();
      expect(wrapper.get('[role="alert"]').text()).toContain("步骤的描述");
      await description.setValue("检查订单编号");
      await wrapper.get("form").trigger("submit");
      expect(wrapper.emitted("save")).toEqual([[{
        title: "创建订单", priority: "P2", intent_steps: [{
          ...item.intent_steps![0], text: "检查订单编号", expected_result: expected,
        }],
      }]]);
      expect(item.intent_steps![0].text).toBe("检查响应");
    } finally {
      wrapper.unmount();
      if (scroll) Object.defineProperty(HTMLElement.prototype, "scrollIntoView", scroll);
      else Reflect.deleteProperty(HTMLElement.prototype, "scrollIntoView");
    }
  });
});
