import { expect, it } from "vitest";
import { renderChatMarkdown } from "./chatMarkdown";

it("preserves blank lines, headings, list markers, and asterisks inside fenced code blocks", () => {
  const md = [
    "下面是示例代码：",
    "```python",
    "# comment line",
    "def calc(a, b):",
    "",
    "    # second block after blank line",
    "    items = [",
    "        -1,",
    "        2 * 3 * 4,",
    "    ]",
    "    return a * b",
    "```",
    "",
    "- 列表项 **加粗**",
  ].join("\n");

  const html = renderChatMarkdown(md);
  expect(html).toContain('<pre class="md-code"><code class="language-python">');
  // Blank line inside fenced block must NOT split <pre> or inject <p>/<br>
  expect(html.match(/<pre class="md-code">/g)?.length).toBe(1);
  expect(html).toContain("# comment line\ndef calc(a, b):\n\n    # second block after blank line");
  expect(html).toContain("2 * 3 * 4,");
  expect(html).not.toContain("<h1>comment line</h1>");
  expect(html).not.toContain("<em> 3 </em>");
  // Markdown outside fenced block still renders normally
  expect(html).toContain("<ul><li>列表项 <strong>加粗</strong></li></ul>");
});
