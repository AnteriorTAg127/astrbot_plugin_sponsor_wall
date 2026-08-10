/**
 * app.js — 页面入口：等待 bridge 就绪，初始化 tab 切换并启动两个功能模块。
 */
import { bridge } from "./common.js";
import * as sponsors from "./sponsors.js";
import * as settings from "./settings.js";

async function main() {
  // 等待父页面注入上下文（bridge 就绪后再调用 API）
  await bridge.ready();

  // tab 切换
  const tabs = document.querySelectorAll(".tab");
  const panels = document.querySelectorAll(".panel");
  tabs.forEach((tab) => {
    tab.addEventListener("click", () => {
      tabs.forEach((t) => t.classList.remove("active"));
      tab.classList.add("active");
      const target = tab.dataset.panel;
      panels.forEach((p) => p.classList.toggle("active", p.id === target));
    });
  });

  // 模块初始化
  sponsors.init();
  settings.init();
}

main().catch((err) => {
  console.error("[sponsor-wall] 页面初始化失败:", err);
});
