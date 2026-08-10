/**
 * common.js — 公共工具（bridge 封装 / DOM 构建 / toast / 确认与输入弹窗）
 *
 * 安全约定：
 * - 所有动态文本一律通过 textContent / el() 构建，禁止 innerHTML 拼接用户或后端数据。
 * - iframe sandbox 未开启 allow-modals，window.confirm / window.prompt 会静默失败，
 *   因此破坏性操作统一走自定义 confirmDialog，输入走 promptDialog。
 */

/** AstrBot 注入的页面 bridge（无需手动引入 SDK） */
export const bridge = window.AstrBotPluginPage;

/**
 * 创建元素；text 通过 textContent 设置（若传入）。
 * @param {string} tag 标签名
 * @param {string} [className] 类名
 * @param {*} [text] 文本内容（自动转字符串）
 */
export function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) {
    node.textContent = String(text);
  }
  return node;
}

/** 顶部轻提示（自动消失，可堆叠） */
export function showToast(msg, type = "info") {
  let box = document.querySelector(".toast-box");
  if (!box) {
    box = el("div", "toast-box");
    document.body.appendChild(box);
  }
  const item = el("div", `toast toast-${type}`, msg);
  box.appendChild(item);
  setTimeout(() => {
    item.classList.add("toast-out");
    setTimeout(() => item.remove(), 320);
  }, 2600);
}

/**
 * 自定义确认弹窗（替代 window.confirm）。
 * @param {string} message 提示文本
 * @param {{danger?: boolean, title?: string}} [opts] danger 时确认按钮为危险样式
 * @returns {Promise<boolean>} 确认 true / 取消 false
 */
export function confirmDialog(message, { danger = false, title = "确认操作" } = {}) {
  return new Promise((resolve) => {
    const overlay = el("div", "modal-overlay");
    const modal = el("div", "modal");
    modal.appendChild(el("div", "modal-head", title));
    modal.appendChild(el("div", "modal-body", message));
    const foot = el("div", "modal-foot");
    const cancelBtn = el("button", "btn btn-ghost", "取消");
    const okBtn = el("button", danger ? "btn btn-danger" : "btn btn-primary", "确认");
    foot.append(cancelBtn, okBtn);
    modal.appendChild(foot);
    overlay.appendChild(modal);
    document.body.appendChild(overlay);

    const close = (result) => {
      overlay.remove();
      resolve(result);
    };

    cancelBtn.addEventListener("click", () => close(false));
    okBtn.addEventListener("click", () => close(true));
    overlay.addEventListener("click", (e) => {
      if (e.target === overlay) close(false);
    });
  });
}

/**
 * 自定义输入弹窗（替代 window.prompt，iframe sandbox 下 prompt 不可用）。
 * @param {string} message 提示文本
 * @param {string} [defaultValue] 默认值
 * @param {{title?: string}} [opts]
 * @returns {Promise<string|null>} 输入的非空字符串；取消或输入为空时返回 null
 */
export function promptDialog(message, defaultValue = "", { title = "输入" } = {}) {
  return new Promise((resolve) => {
    const overlay = el("div", "modal-overlay");
    const modal = el("div", "modal");
    modal.appendChild(el("div", "modal-head", title));
    const body = el("div", "modal-body");
    const form = el("div", "modal-form");
    const msgItem = el("div", "form-item");
    msgItem.appendChild(el("label", "", message));
    const input = document.createElement("input");
    input.type = "text";
    input.value = defaultValue;
    input.placeholder = "请输入";
    msgItem.appendChild(input);
    form.appendChild(msgItem);
    body.appendChild(form);
    modal.appendChild(body);

    const foot = el("div", "modal-foot");
    const cancelBtn = el("button", "btn btn-ghost", "取消");
    const okBtn = el("button", "btn btn-primary", "确定");
    foot.append(cancelBtn, okBtn);
    modal.appendChild(foot);
    overlay.appendChild(modal);
    document.body.appendChild(overlay);

    const close = (result) => {
      overlay.remove();
      resolve(result);
    };

    cancelBtn.addEventListener("click", () => close(null));
    okBtn.addEventListener("click", () => {
      const value = input.value.trim();
      close(value === "" ? null : value);
    });
    overlay.addEventListener("click", (e) => {
      if (e.target === overlay) close(null);
    });
    input.addEventListener("keydown", (e) => {
      if (e.key === "Enter") okBtn.click();
      if (e.key === "Escape") close(null);
    });
    input.focus();
  });
}

/**
 * 金额格式化：¥1,234.56（非法值原样字符串返回）
 * @param {*} value
 */
export function fmtMoney(value) {
  const n = Number(value);
  if (!Number.isFinite(n)) return String(value);
  return (
    "¥" +
    n.toLocaleString("zh-CN", {
      minimumFractionDigits: 2,
      maximumFractionDigits: 2,
    })
  );
}

/** 当前本地时间，格式化为 datetime-local 输入框可用的 "YYYY-MM-DDTHH:mm" */
export function nowLocal() {
  const d = new Date();
  const p = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}T${p(
    d.getHours()
  )}:${p(d.getMinutes())}`;
}

/** datetime-local 值 → 服务端时间格式 "%Y-%m-%d %H:%M:%S" */
export function toServerTime(dtLocal) {
  return dtLocal.replace("T", " ") + ":00";
}
