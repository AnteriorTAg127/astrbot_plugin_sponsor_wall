/**
 * settings.js — Tab2 显示设置
 *
 * - 进入页面 apiGet "sponsor/settings" 回填表单；
 * - 「保存」：收集全量配置 → apiPost "sponsor/settings"（body 平铺）；
 * - 「预览」：apiPost "sponsor/preview" → data.image（base64 data URL）显示到 <img>。
 *
 * 配置键：title / subtitle / show_nickname / show_qq / show_amount / show_times /
 *         show_bio / mask_qq / sort_rule / default_limit / theme_color /
 *         theme_mode / dark_start / light_start
 */
import { bridge, el, showToast } from "./common.js";

/** 字段缺失时的回退默认值（服务端应返回全量配置，这里仅兜底） */
const DEFAULTS = {
  title: "赞助贡献榜",
  subtitle: "",
  show_nickname: true,
  show_qq: true,
  show_amount: true,
  show_times: false,
  show_bio: true,
  mask_qq: true,
  sort_rule: "amount_desc",
  default_limit: 20,
  theme_color: "#3B82F6",
  theme_mode: "auto",
  dark_start: "22:00",
  light_start: "08:00",
};

/** 模块入口：绑定事件并回填配置 */
export function init() {
  document.getElementById("btn-save-settings").addEventListener("click", saveSettings);
  document.getElementById("btn-preview").addEventListener("click", preview);
  loadSettings();
}

/** 拉取当前配置并回填表单 */
async function loadSettings() {
  try {
    const cfg = (await bridge.apiGet("sponsor/settings")) || {};
    applySettings(cfg);
  } catch (err) {
    showToast(`配置加载失败：${err.message}`, "error");
  }
}

/** 回填表单（缺失字段用默认值兜底） */
function applySettings(cfg) {
  const val = (key, fallback) => (cfg[key] === undefined || cfg[key] === null ? fallback : cfg[key]);

  document.getElementById("set-title").value = val("title", DEFAULTS.title);
  document.getElementById("set-subtitle").value = val("subtitle", DEFAULTS.subtitle);
  document.getElementById("set-show-nickname").checked = Boolean(
    val("show_nickname", DEFAULTS.show_nickname)
  );
  document.getElementById("set-show-qq").checked = Boolean(val("show_qq", DEFAULTS.show_qq));
  document.getElementById("set-show-amount").checked = Boolean(
    val("show_amount", DEFAULTS.show_amount)
  );
  document.getElementById("set-show-times").checked = Boolean(
    val("show_times", DEFAULTS.show_times)
  );
  document.getElementById("set-show-bio").checked = Boolean(
    val("show_bio", DEFAULTS.show_bio)
  );
  document.getElementById("set-mask-qq").checked = Boolean(val("mask_qq", DEFAULTS.mask_qq));
  document.getElementById("set-sort").value = val("sort_rule", DEFAULTS.sort_rule);
  document.getElementById("set-limit").value = String(val("default_limit", DEFAULTS.default_limit));
  document.getElementById("set-color").value = val("theme_color", DEFAULTS.theme_color);
  document.getElementById("set-theme-mode").value = val("theme_mode", DEFAULTS.theme_mode);
  document.getElementById("set-dark-start").value = val("dark_start", DEFAULTS.dark_start);
  document.getElementById("set-light-start").value = val("light_start", DEFAULTS.light_start);
}

/** 收集表单为全量配置（平铺 JSON body） */
function collectSettings() {
  const limit = parseInt(document.getElementById("set-limit").value, 10);
  const clampedLimit = Number.isFinite(limit) ? Math.min(100, Math.max(1, limit)) : DEFAULTS.default_limit;
  return {
    title: document.getElementById("set-title").value.trim() || DEFAULTS.title,
    subtitle: document.getElementById("set-subtitle").value.trim(),
    show_nickname: document.getElementById("set-show-nickname").checked,
    show_qq: document.getElementById("set-show-qq").checked,
    show_amount: document.getElementById("set-show-amount").checked,
    show_times: document.getElementById("set-show-times").checked,
    show_bio: document.getElementById("set-show-bio").checked,
    mask_qq: document.getElementById("set-mask-qq").checked,
    sort_rule: document.getElementById("set-sort").value,
    default_limit: clampedLimit,
    theme_color: document.getElementById("set-color").value,
    theme_mode: document.getElementById("set-theme-mode").value,
    dark_start: document.getElementById("set-dark-start").value || DEFAULTS.dark_start,
    light_start: document.getElementById("set-light-start").value || DEFAULTS.light_start,
  };
}

/** 保存全量配置 */
async function saveSettings() {
  const btn = document.getElementById("btn-save-settings");
  btn.disabled = true;
  try {
    await bridge.apiPost("sponsor/settings", collectSettings());
    showToast("配置已保存", "success");
  } catch (err) {
    showToast(`保存失败：${err.message}`, "error");
  } finally {
    btn.disabled = false;
  }
}

/** 预览：调用后端渲染流水线，展示返回的效果图 */
async function preview() {
  const btn = document.getElementById("btn-preview");
  const box = document.getElementById("preview-box");
  btn.disabled = true;
  try {
    const data = await bridge.apiPost("sponsor/preview", {});
    if (!data || typeof data.image !== "string") {
      throw new Error("预览响应缺少 image 字段");
    }
    box.textContent = "";
    const img = el("img", "preview-img");
    img.src = data.image; // data:image/png;base64,...（后端生成，非用户输入）
    img.alt = "赞助贡献榜预览";
    box.appendChild(img);
  } catch (err) {
    showToast(`预览失败：${err.message}`, "error");
  } finally {
    btn.disabled = false;
  }
}
