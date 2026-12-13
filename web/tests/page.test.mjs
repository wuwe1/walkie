// 通话页的硬性要求：任何地方都不能有渐变；不发任何外部请求；浅色、深色两套 token 的文字对比度都要 ≥ 4.5:1，
// theme-color 跟着面板色。改 index.html 时这里先红。
import assert from "node:assert/strict";
import { readFileSync, readdirSync } from "node:fs";
import { test } from "node:test";

const WEB = new URL("../", import.meta.url);
const html = readFileSync(new URL("index.html", WEB), "utf8");
const ours = ["index.html", "call.js", "control.js", "lever.js", "protobuf.js", "capture-worklet.js"];

test("没有渐变", () => {
  for (const { name } of readdirSync(WEB, { withFileTypes: true }).filter((f) => f.isFile())) {
    assert.doesNotMatch(readFileSync(new URL(name, WEB), "utf8"), /gradient\s*\(/i, name);
  }
});

test("不引用外部资源：没有绝对 URL、没有 @import，脚本只从本站相对地引入", () => {
  // audio-output-processor.js 是 vendor 进来的，注释里有许可证的网址，不算请求
  for (const name of ours) {
    const src = readFileSync(new URL(name, WEB), "utf8");
    assert.doesNotMatch(src, /\b(?:https?:)?\/\/[a-z0-9-]+\.[a-z]/i, name);
    assert.doesNotMatch(src, /@import/, name);
    for (const [, from] of src.matchAll(/\bfrom\s+"([^"]+)"/g)) assert.match(from, /^\.\//, `${name}: ${from}`);
  }
  for (const [, url] of html.matchAll(/\b(?:src|href)="([^"]+)"/g)) assert.match(url, /^\/web\//, url);
});

/** index.html 里的 token：浅色是第一个 :root，深色是 prefers-color-scheme: dark 里的 :root 覆盖上去。 */
function tokens() {
  const vars = (block) => Object.fromEntries([...block.matchAll(/--([a-z-]+):\s*(#[0-9a-f]{6})\b/gi)].map(([, k, v]) => [k, v.toLowerCase()]));
  const light = vars(html.match(/:root\s*\{([^}]*)\}/)[1]);
  const dark = { ...light, ...vars(html.match(/prefers-color-scheme:\s*dark\)\s*\{[^{]*?:root\s*\{([^}]*)\}/)[1]) };
  return { light, dark };
}

function luminance(hex) {
  const [r, g, b] = [1, 3, 5].map((i) => {
    const c = parseInt(hex.slice(i, i + 2), 16) / 255;
    return c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
  });
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}

export function contrast(a, b) {
  const [hi, lo] = [luminance(a), luminance(b)].sort((x, y) => y - x);
  return (hi + 0.05) / (lo + 0.05);
}

// 页面上出现的每一种 字色 / 底色 组合
const PAIRS = [
  ["ink", "panel"], // 正文、读数、大字
  ["mid", "panel"], // 标签、副标题
  ["panel", "ink"], // 反色：静音按下、接通键、用户说话时的电平表
  ["on-accent", "accent"], // walkie 说话时的电平表、拨过的拨杆
];

for (const theme of ["light", "dark"]) {
  test(`${theme}：文字对比度都 ≥ 4.5:1`, (t) => {
    const tk = tokens()[theme];
    for (const [fg, bg] of PAIRS) {
      const ratio = contrast(tk[fg], tk[bg]);
      t.diagnostic(`${fg} ${tk[fg]} / ${bg} ${tk[bg]} = ${ratio.toFixed(2)}:1`);
      assert.ok(ratio >= 4.5, `${theme} ${fg} on ${bg}: ${ratio.toFixed(2)}`);
    }
  });
}

test("theme-color 和面板色一致，两套都有", () => {
  const { light, dark } = tokens();
  const meta = (scheme) => html.match(new RegExp(`name="theme-color" media="\\(prefers-color-scheme: ${scheme}\\)" content="(#[0-9a-f]{6})"`, "i"))?.[1];
  assert.equal(meta("light"), light.panel);
  assert.equal(meta("dark"), dark.panel);
  assert.equal(dark.accent, light.accent); // 橙色不变
});
