/**
 * sponsors.js — Tab1 赞助者管理
 *
 * - 聚合列表（昵称/QQ/总额/笔数/最近时间），行点击展开每笔明细；
 * - 明细行可删除单笔（confirmDialog + sponsor/delete）；
 * - 行操作：新增一笔（表单，QQ 预填）、编辑昵称（promptDialog + sponsor/update）、删除全部（confirmDialog + sponsor/delete_qq）；
 * - 顶部添加赞助者（sponsor/add）。
 *
 * 安全：所有动态文本 textContent / el() 构建；破坏性操作一律 confirmDialog。
 */
import {
  bridge,
  el,
  showToast,
  confirmDialog,
  promptDialog,
  fmtMoney,
  nowLocal,
  toServerTime,
} from "./common.js";

/** 聚合列表（sponsor/list 返回的 items） */
let items = [];
/** 当前展开明细的 QQ */
let expandedQq = null;

/** 模块入口：绑定事件并加载列表 */
export function init() {
  document.getElementById("btn-add-sponsor").addEventListener("click", () => {
    openSponsorForm(null);
  });
  document.getElementById("btn-refresh-list").addEventListener("click", loadList);
  document.getElementById("btn-refresh-all").addEventListener("click", refreshAllNicknames);
  loadList();
}

/** 刷新全部昵称：后端逐个拉取，仅对成功拉到的 QQ 清除手动状态 */
async function refreshAllNicknames() {
  const ok = await confirmDialog(
    "刷新全部昵称会覆盖用户手动设置或清空的昵称，并重新拉取所有赞助者的昵称。确定继续吗？",
    { danger: true, title: "确认刷新全部昵称" }
  );
  if (!ok) return;
  const btn = document.getElementById("btn-refresh-all");
  btn.disabled = true;
  try {
    const data = await bridge.apiPost("sponsor/refresh_all", {});
    const count = data?.count ?? 0;
    showToast(`已刷新 ${count} 位赞助者的昵称`, "success");
    loadList();
  } catch (err) {
    showToast(`刷新失败：${err.message}`, "error");
  } finally {
    btn.disabled = false;
  }
}

/** 刷新单个 QQ 的昵称（行内操作） */
async function refreshNickname(item) {
  try {
    await bridge.apiPost("sponsor/refresh", { qq: item.qq });
    showToast(`已刷新 QQ ${item.qq} 的昵称`, "success");
    loadList();
  } catch (err) {
    showToast(`刷新失败：${err.message}`, "error");
  }
}

/** 拉取聚合列表并渲染 */
async function loadList() {
  const box = document.getElementById("sponsor-list");
  box.textContent = "";
  box.appendChild(el("div", "list-loading", "加载中…"));
  try {
    const data = await bridge.apiGet("sponsor/list");
    items = Array.isArray(data?.items) ? data.items : [];
    expandedQq = null;
    renderList();
  } catch (err) {
    box.textContent = "";
    box.appendChild(el("div", "empty-state", `列表加载失败：${err.message}`));
  }
}

/** 渲染聚合列表（含展开的明细行） */
function renderList() {
  const box = document.getElementById("sponsor-list");
  box.textContent = "";
  if (items.length === 0) {
    box.appendChild(
      el("div", "empty-state", "暂无赞助记录，点击右上角「添加赞助者」开始登记。")
    );
    return;
  }

  const table = el("table", "table");
  const thead = el("thead");
  const headRow = el("tr");
  ["昵称", "QQ", "总额", "笔数", "最近时间", "操作"].forEach((h) => {
    headRow.appendChild(el("th", "", h));
  });
  thead.appendChild(headRow);
  table.appendChild(thead);

  const tbody = el("tbody");
  for (const item of items) {
    tbody.appendChild(buildMainRow(item));
    if (item.qq === expandedQq) {
      tbody.appendChild(buildDetailRow(item.qq));
    }
  }
  table.appendChild(tbody);
  box.appendChild(table);
}

/** 构建聚合主行 */
function buildMainRow(item) {
  const tr = el("tr", "row-main" + (item.qq === expandedQq ? " row-expanded" : ""));

  const nickCell = el("td");
  if (item.nickname) {
    nickCell.appendChild(el("span", "", item.nickname));
  } else {
    // 昵称拉取是异步的，未成功前显示灰字占位
    nickCell.appendChild(el("span", "pending", "待拉取…"));
  }
  if (item.bio) {
    const bio = el("div", "bio-cell", item.bio);
    nickCell.appendChild(bio);
  }
  tr.appendChild(nickCell);
  tr.appendChild(el("td", "", item.qq));
  tr.appendChild(el("td", "td-amount", fmtMoney(item.total)));
  tr.appendChild(el("td", "", String(item.times)));
  tr.appendChild(el("td", "td-time", item.last_time || "-"));

  const opCell = el("td", "td-ops");
  const addBtn = el("button", "btn btn-ghost btn-sm", "新增一笔");
  addBtn.addEventListener("click", (e) => {
    e.stopPropagation();
    openSponsorForm(item.qq);
  });
  const nickBtn = el("button", "btn btn-ghost btn-sm", "编辑昵称");
  nickBtn.addEventListener("click", (e) => {
    e.stopPropagation();
    editNickname(item);
  });
  const refreshNickBtn = el("button", "btn btn-ghost btn-sm", "刷新昵称");
  refreshNickBtn.addEventListener("click", (e) => {
    e.stopPropagation();
    refreshNickname(item);
  });
  const bioBtn = el("button", "btn btn-ghost btn-sm", "编辑介绍");
  bioBtn.addEventListener("click", (e) => {
    e.stopPropagation();
    editBio(item);
  });
  const delBtn = el("button", "btn btn-danger btn-sm", "删除全部");
  delBtn.addEventListener("click", (e) => {
    e.stopPropagation();
    deleteAll(item);
  });
  opCell.append(addBtn, nickBtn, refreshNickBtn, bioBtn, delBtn);
  tr.appendChild(opCell);

  tr.addEventListener("click", () => {
    expandedQq = expandedQq === item.qq ? null : item.qq;
    renderList();
  });
  return tr;
}

/** 构建明细展开行（跨列，内容异步加载） */
function buildDetailRow(qq) {
  const tr = el("tr", "detail-row");
  const td = el("td");
  td.colSpan = 6;
  const box = el("div", "detail-box");
  box.appendChild(el("div", "list-loading", "加载明细…"));
  td.appendChild(box);
  tr.appendChild(td);
  loadDetail(qq, box);
  return tr;
}

/** 异步加载某 QQ 的每笔明细 */
async function loadDetail(qq, box) {
  try {
    const data = await bridge.apiGet("sponsor/detail", { qq });
    const records = Array.isArray(data?.items) ? data.items : [];
    box.textContent = "";
    if (records.length === 0) {
      box.appendChild(el("div", "empty-state", "暂无明细记录。"));
      return;
    }

    const table = el("table", "table detail-table");
    const thead = el("thead");
    const headRow = el("tr");
    ["金额", "时间", "备注", "操作"].forEach((h) => {
      headRow.appendChild(el("th", "", h));
    });
    thead.appendChild(headRow);
    table.appendChild(thead);

    const tbody = el("tbody");
    for (const rec of records) {
      const tr = el("tr");
      tr.appendChild(el("td", "td-amount", fmtMoney(rec.amount)));
      tr.appendChild(el("td", "td-time", rec.time || "-"));
      tr.appendChild(el("td", "td-remark", rec.remark || "-"));
      const op = el("td", "td-ops");
      const editBtn = el("button", "btn btn-ghost btn-sm", "编辑");
      editBtn.addEventListener("click", () => editRecord(rec));
      const delBtn = el("button", "btn btn-danger btn-sm", "删除");
      delBtn.addEventListener("click", () => deleteRecord(rec));
      op.append(editBtn, delBtn);
      tr.appendChild(op);
      tbody.appendChild(tr);
    }
    table.appendChild(tbody);
    box.appendChild(table);
  } catch (err) {
    box.textContent = "";
    box.appendChild(el("div", "empty-state", `明细加载失败：${err.message}`));
  }
}

/** 删除单笔明细（confirmDialog + sponsor/delete） */
async function deleteRecord(rec) {
  const ok = await confirmDialog(
    `确定删除这笔 ${fmtMoney(rec.amount)}（${rec.time || "时间未知"}）的赞助记录？\n删除后不可恢复。`,
    { danger: true, title: "删除赞助记录" }
  );
  if (!ok) return;
  try {
    await bridge.apiPost("sponsor/delete", { ids: [rec.id] });
    showToast("已删除", "success");
    loadList();
  } catch (err) {
    showToast(`删除失败：${err.message}`, "error");
  }
}

/** 删除某 QQ 全部记录（confirmDialog + sponsor/delete_qq） */
async function deleteAll(item) {
  const ok = await confirmDialog(
    `确定删除 QQ ${item.qq} 的全部 ${item.times} 笔赞助记录？\n此操作不可恢复。`,
    { danger: true, title: "删除全部记录" }
  );
  if (!ok) return;
  try {
    await bridge.apiPost("sponsor/delete_qq", { qq: item.qq });
    showToast("已删除", "success");
    loadList();
  } catch (err) {
    showToast(`删除失败：${err.message}`, "error");
  }
}

/** 编辑单笔明细（金额/时间/备注）→ sponsor/update */
function editRecord(rec) {
  const overlay = el("div", "modal-overlay");
  const modal = el("div", "modal");
  modal.appendChild(el("div", "modal-head", `编辑赞助记录（${fmtMoney(rec.amount)}）`));

  const form = el("div", "modal-form");
  const amtItem = el("div", "form-item");
  amtItem.appendChild(el("label", "", "金额（¥）*"));
  const amtInput = document.createElement("input");
  amtInput.type = "number";
  amtInput.min = "0.01";
  amtInput.step = "0.01";
  amtInput.value = String(rec.amount);
  amtItem.appendChild(amtInput);

  const timeItem = el("div", "form-item");
  timeItem.appendChild(el("label", "", "时间"));
  const timeInput = document.createElement("input");
  timeInput.type = "datetime-local";
  timeInput.value = rec.time ? rec.time.replace(" ", "T") : nowLocal();
  timeItem.appendChild(timeInput);

  const remarkItem = el("div", "form-item");
  remarkItem.appendChild(el("label", "", "备注（仅后台可见）"));
  const remarkInput = document.createElement("input");
  remarkInput.type = "text";
  remarkInput.value = rec.remark || "";
  remarkItem.appendChild(remarkInput);

  form.append(amtItem, timeItem, remarkItem);

  const foot = el("div", "modal-foot");
  const cancelBtn = el("button", "btn btn-ghost", "取消");
  const submitBtn = el("button", "btn btn-primary", "保存");
  foot.append(cancelBtn, submitBtn);

  modal.append(form, foot);
  overlay.appendChild(modal);
  document.body.appendChild(overlay);

  const close = () => overlay.remove();
  cancelBtn.addEventListener("click", close);
  amtInput.focus();

  submitBtn.addEventListener("click", async () => {
    const amount = Number(amtInput.value);
    if (!Number.isFinite(amount) || amount <= 0) {
      showToast("金额必须大于 0", "error");
      return;
    }
    const payload = { id: rec.id, amount, remark: remarkInput.value.trim() };
    if (timeInput.value) {
      payload.time = toServerTime(timeInput.value);
    }
    submitBtn.disabled = true;
    try {
      await bridge.apiPost("sponsor/update", payload);
      showToast("已保存", "success");
      close();
      loadList();
    } catch (err) {
      showToast(`保存失败：${err.message}`, "error");
      submitBtn.disabled = false;
    }
  });
}

/** 编辑某人的一句话介绍（按 QQ 设置，作用于其全部记录）→ sponsor/update */
async function editBio(item) {
  const value = await promptDialog("请输入一句话介绍（留空清除）：", item.bio || "", {
    title: "编辑介绍",
  });
  if (value === null) return;
  try {
    const detail = await bridge.apiGet("sponsor/detail", { qq: item.qq });
    const first = Array.isArray(detail?.items) ? detail.items[0] : null;
    if (!first) {
      showToast("该赞助者暂无记录，无法更新", "error");
      return;
    }
    await bridge.apiPost("sponsor/update", { id: first.id, bio: value ?? "" });
    showToast(value ? "介绍已更新" : "介绍已清除", "success");
    loadList();
  } catch (err) {
    showToast(`更新失败：${err.message}`, "error");
  }
}

/** 编辑昵称：promptDialog 输入 → sponsor/update（按记录 id 更新，昵称作用于该 QQ 全部记录） */
async function editNickname(item) {
  const value = await promptDialog(
    "请输入该赞助者的昵称（留空并确定可清除昵称；点「刷新昵称」可恢复自动拉取）：",
    item.nickname || "",
    { title: "编辑昵称" }
  );
  if (value === null) return;
  try {
    // update 契约按记录 id 定位，昵称会同步到该 QQ 全部记录；取该 QQ 任意一条记录 id
    const detail = await bridge.apiGet("sponsor/detail", { qq: item.qq });
    const first = Array.isArray(detail?.items) ? detail.items[0] : null;
    if (!first) {
      showToast("该赞助者暂无记录，无法更新", "error");
      return;
    }
    await bridge.apiPost("sponsor/update", {
      id: first.id,
      nickname: value === "" ? "" : value,
    });
    showToast(value ? "昵称已更新" : "昵称已清除", "success");
    loadList();
  } catch (err) {
    showToast(`更新失败：${err.message}`, "error");
  }
}

/**
 * 添加赞助者 / 新增一笔表单弹窗。
 * @param {string|null} prefillQq 已有赞助者时预填 QQ（只读），否则为顶部添加
 */
function openSponsorForm(prefillQq) {
  const overlay = el("div", "modal-overlay");
  const modal = el("div", "modal");
  modal.appendChild(
    el("div", "modal-head", prefillQq ? `为 QQ ${prefillQq} 新增一笔` : "添加赞助者")
  );

  const form = el("div", "modal-form");
  const qqItem = el("div", "form-item");
  qqItem.appendChild(el("label", "", "QQ 号 *"));
  const qqInput = document.createElement("input");
  qqInput.type = "text";
  qqInput.placeholder = "纯数字 5-12 位";
  if (prefillQq) {
    qqInput.value = prefillQq;
    qqInput.readOnly = true;
    qqInput.classList.add("input-readonly");
  }
  qqItem.appendChild(qqInput);

  const amtItem = el("div", "form-item");
  amtItem.appendChild(el("label", "", "金额（¥）*"));
  const amtInput = document.createElement("input");
  amtInput.type = "number";
  amtInput.min = "0.01";
  amtInput.step = "0.01";
  amtInput.placeholder = "如 50.00";
  amtItem.appendChild(amtInput);

  const timeItem = el("div", "form-item");
  timeItem.appendChild(el("label", "", "时间（留空为当前时间）"));
  const timeInput = document.createElement("input");
  timeInput.type = "datetime-local";
  timeInput.value = nowLocal();
  timeItem.appendChild(timeInput);

  const remarkItem = el("div", "form-item");
  remarkItem.appendChild(el("label", "", "备注（仅后台可见，可选）"));
  const remarkInput = document.createElement("input");
  remarkInput.type = "text";
  remarkInput.placeholder = "可选";
  remarkItem.appendChild(remarkInput);

  form.append(qqItem, amtItem, timeItem, remarkItem);

  const foot = el("div", "modal-foot");
  const cancelBtn = el("button", "btn btn-ghost", "取消");
  const submitBtn = el("button", "btn btn-primary", "保存");
  foot.append(cancelBtn, submitBtn);

  modal.append(form, foot);
  overlay.appendChild(modal);
  document.body.appendChild(overlay);

  const close = () => overlay.remove();
  cancelBtn.addEventListener("click", close);
  qqInput.focus();

  submitBtn.addEventListener("click", async () => {
    const qq = qqInput.value.trim();
    const amount = Number(amtInput.value);
    if (!/^\d{5,12}$/.test(qq)) {
      showToast("QQ 号须为 5-12 位纯数字", "error");
      return;
    }
    if (!Number.isFinite(amount) || amount <= 0) {
      showToast("金额必须大于 0", "error");
      return;
    }
    // body 平铺 JSON；time 可选（留空由后端默认当前时间）
    const payload = { qq, amount, remark: remarkInput.value.trim() };
    if (timeInput.value) {
      payload.time = toServerTime(timeInput.value);
    }
    submitBtn.disabled = true;
    try {
      await bridge.apiPost("sponsor/add", payload);
      showToast("已添加", "success");
      close();
      loadList();
    } catch (err) {
      showToast(`添加失败：${err.message}`, "error");
      submitBtn.disabled = false;
    }
  });
}
