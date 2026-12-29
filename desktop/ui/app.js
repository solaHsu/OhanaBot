"use strict";

const element = (id) => document.getElementById(id);
const tauri = window.__TAURI__?.core;
const apps = {
  qq: {
    name: "QQ", icon: "Q", placeholder: "例如 123456789", identifier: "OneBot 11 正向 WebSocket 地址",
    example: "ws://127.0.0.1:3001", secret: "网关 Token（按需）", help: "先在 OneBot 网关登录 QQ，再连接此处。",
  },
  feishu: {
    name: "飞书", icon: "飞", placeholder: "例如 oc_群聊ID", identifier: "App ID",
    example: "cli_…", secret: "App Secret", help: "在浏览器用自己的飞书账号授权，同步你的会话。",
  },
};
const connectionLabels = { disconnected: "未连接", connecting: "连接中", authorizing: "待登录", connected: "已连接", reconnecting: "重连中", error: "连接异常" };
const names = { chat: "主对话", activity: "活动记录", qq: "QQ", feishu: "飞书" };
const dateFormat = new Intl.DateTimeFormat("zh-CN", { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hourCycle: "h23" });
const editor = element("chat-input");
const groups = element("app-groups");
const trackingSearch = element("conversation-search");
const identifier = element("connection-identifier");
const secret = element("connection-secret");
const qqMode = element("qq-mode");
let workspace = null;
let page = "chat";
let filter = "all";
let busy = false;
let pendingMessage = "";
let operation = 0;
let polling = false;
let privateChats = new Set();
let catalogStamp = "";

function make(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text) node.textContent = text;
  return node;
}

async function request(action, payload = {}) {
  const result = tauri
    ? await tauri.invoke("desktop_request", { action, payload })
    : await previewRequest(action, payload);
  if (result.error) throw new Error(result.error);
  return result.data;
}

async function previewRequest(action, payload) {
  const response = await fetch("/api/desktop", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ action, payload }),
  });
  if (!response.ok) throw new Error("无法连接本地预览服务");
  return response.json();
}

function showNotice(text) {
  const notice = element("notice");
  notice.hidden = !text;
  notice.textContent = text || "";
}

function updateControls() {
  for (const button of document.querySelectorAll("[data-operation]")) {
    button.disabled = busy || !workspace;
  }
  element("send").disabled = busy || !workspace || !editor.value.trim();
  for (const input of document.querySelectorAll(".tracking-choice input")) input.disabled = busy || !workspace;
  if (apps[page]) {
    const state = workspace?.connections[page]?.state || "disconnected";
    const active = ["connecting", "authorizing", "connected", "reconnecting"].includes(state);
    element("connect-app").disabled = busy || !workspace || active;
    qqMode.disabled = busy || active;
    element("disconnect-app").hidden = state === "disconnected";
    element("disconnect-app").textContent = ["connecting", "authorizing"].includes(state) ? "取消登录" : "断开";
    identifier.disabled = secret.disabled = busy || active;
  }
}

async function perform(action, payload, errorTarget = showNotice) {
  if (busy) return false;
  operation += 1;
  busy = true;
  showNotice("");
  updateControls();
  try {
    const previous = workspace?.connections;
    workspace = await request(action, payload);
    if (previous && apps[page] && previous[page].scope_account !== workspace.connections[page].scope_account) {
      loadScope(workspace.apps[page]);
    }
    showNotice(workspace.notice);
    return true;
  } catch (error) {
    errorTarget(error.message || String(error));
    return false;
  } finally {
    busy = false;
    if (action === "send") pendingMessage = "";
    render();
    updateControls();
  }
}

function selectPage(next) {
  page = next;
  for (const button of document.querySelectorAll(".nav-item")) {
    if (button.dataset.page === page) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  }
  element("section-name").textContent = apps[page] ? "外部应用" : "工作台";
  element("page-name").textContent = names[page];
  element("page-chat").hidden = page !== "chat";
  element("page-activity").hidden = page !== "activity";
  element("page-app").hidden = !apps[page];
  if (apps[page]) loadAppForm();
  updateControls();
  if (page === "chat") scrollToEnd();
}

function groupLines() {
  return [...new Set(groups.value.split(/\r?\n/).map((line) => line.trim()).filter(Boolean))];
}

function updateGroupCount() {
  element("group-count").textContent = `${groupLines().length} 个群 · ${privateChats.size} 个私聊`;
}

function renderCatalog(force = false) {
  if (!apps[page]) return;
  const connection = workspace?.connections[page] || {};
  const rows = connection.conversations || [];
  const stamp = JSON.stringify([page, connection.scope_account, connection.state, rows]);
  if (!force && catalogStamp === stamp) return;
  catalogStamp = stamp;
  const selection = { group: new Set(groupLines()), private: privateChats };
  const filter = trackingSearch.value.trim().toLocaleLowerCase();
  const available = rows.length || selection.group.size || selection.private.size;
  element("conversation-picker").hidden = !available;
  element("tracking-status").textContent = rows.length ? "" : connection.state !== "connected"
    ? "连接账号后可查看群聊和私聊。" : Array.isArray(connection.conversations)
      ? "平台暂未返回可选会话。" : "正在读取会话列表。";
  for (const kind of ["group", "private"]) {
    const entries = new Map(rows.filter(row => row.kind === kind).map(row => [row.id, row]));
    for (const id of selection[kind]) {
      if (!entries.has(id)) entries.set(id, { id, kind, name: id });
    }
    const matched = [...entries.values()].filter(row => `${row.name} ${row.id}`.toLocaleLowerCase().includes(filter));
    matched.sort((a, b) => a.name.localeCompare(b.name, "zh-CN", { numeric: true }));
    const container = element(kind === "group" ? "tracking-groups" : "tracking-private");
    const scroll = container.scrollTop;
    container.replaceChildren();
    for (const { id, name } of matched) {
      const label = make("label", "tracking-choice");
      const input = make("input");
      input.type = "checkbox";
      input.checked = selection[kind].has(id);
      input.disabled = busy || !workspace;
      input.addEventListener("change", () => {
        const selected = kind === "group" ? new Set(groupLines()) : privateChats;
        if (input.checked) selected.add(id);
        else selected.delete(id);
        if (kind === "group") groups.value = [...selected].join("\n");
        updateGroupCount();
      });
      const text = make("span", "tracking-name", name);
      if (id !== name) text.append(make("small", "", id));
      label.append(input, text);
      container.append(label);
    }
    if (!matched.length) container.append(make("p", "tracking-empty", filter ? "没有匹配的会话" : "暂无会话"));
    container.scrollTop = scroll;
  }
}

function loadScope(config) {
  const account = workspace?.connections[page]?.scope_account;
  element("groups-help").textContent = account ? `勾选后保存，收录范围关联账号 ${account}。` : "勾选会话并保存。";
  groups.value = config?.groups.join("\n") || "";
  privateChats = new Set(config?.private_chats || []);
  element("settings-note").textContent = "";
  updateGroupCount();
  renderCatalog(true);
}

function loadAppForm() {
  const app = apps[page];
  const config = workspace?.apps[page];
  const icon = element("app-icon");
  icon.className = `app-mark large ${page}-mark`;
  icon.textContent = app.icon;
  element("app-title").textContent = app.name;
  element("app-description").textContent = "连接账号并设置要收录的会话。";
  element("identifier-label").textContent = app.identifier;
  element("secret-label").textContent = app.secret;
  identifier.placeholder = app.example;
  identifier.value = workspace?.connections[page]?.identifier || (page === "qq" ? app.example : "");
  secret.value = "";
  groups.placeholder = app.placeholder;
  trackingSearch.value = "";
  element("manual-groups").open = false;
  loadScope(config);
  renderConnections();
}

function renderConnectionForm() {
  const qq = page === "qq";
  const managed = qq && qqMode.value !== "manual";
  const scan = qqMode.value === "napcat_scan";
  element("qq-gateway-mode").hidden = !qq;
  element("connection-fields").hidden = managed;
  element("feishu-callback").hidden = page !== "feishu";
  identifier.required = !managed;
  secret.required = page === "feishu";
  element("connection-help").textContent = managed ? "从 Ohana 启动 NapCat，用自己的 QQ 账号登录。" : apps[page].help;
  element("connect-app").textContent = managed ? (scan ? "扫码登录 QQ" : "连接 QQ") : page === "feishu" ? "用飞书账号登录" : "连接";
  const localRuntime = workspace?.connections.qq.napcat_available;
  element("connection-note").textContent = managed
    ? (localRuntime ? (scan ? "" : "优先恢复上次的登录，需要重新验证时再扫码。") : "首次使用需提供 NapCat v4.18.42 Windows Node 便携版。")
    : "凭证仅用于本次运行。重启后需要重新连接。";
}

function renderConnections() {
  for (const name of Object.keys(apps)) {
    const connection = workspace?.connections[name];
    element(`${name}-nav-state`).textContent = connectionLabels[connection?.state] || "未连接";
  }
  if (!apps[page]) return;
  renderConnectionForm();
  const connection = workspace?.connections[page] || {};
  const state = connection.state || "disconnected";
  element("connection-status").dataset.state = state;
  element("connection-state").textContent = connectionLabels[state];
  const account = connection.account ? `接入账号 ${connection.account}` : "";
  element("connection-detail").textContent = [account, connection.detail].filter(Boolean).join(" · ");
  const authorization = page === "feishu" && state === "authorizing" ? connection.authorization_url : "";
  const link = element("feishu-login-url");
  element("feishu-authorization").hidden = !authorization;
  if (authorization) link.href = authorization;
  else link.removeAttribute("href");
  const qr = page === "qq" && state === "authorizing" && connection.qr_png;
  const qrImage = element("qq-qr-image");
  element("qq-qr").hidden = !qr;
  if (qr) {
    const src = `data:image/png;base64,${qr}`;
    if (qrImage.getAttribute("src") !== src) qrImage.src = src;
  } else qrImage.removeAttribute("src");
  element("archive-card").hidden = !connection.account;
  element("archive-messages").textContent = connection.messages ?? "—";
  element("archive-images").textContent = connection.images ?? "—";
  element("archive-pending").textContent = connection.pending_images ?? "—";
  element("archive-failed").textContent = connection.failed_images ?? "—";
  element("archive-received").textContent = connection.stats_error ? "暂时无法读取收录统计" : connection.last_message_at
    ? `最近收录 ${dateFormat.format(new Date(connection.last_message_at))}` : "还没有收到符合收录范围的消息";
  renderCatalog();
}

async function refreshConnections() {
  if (!workspace || busy || polling || (!apps[page] && !Object.values(workspace.connections).some(item => item.state !== "disconnected"))) return;
  const requested = operation;
  polling = true;
  try {
    const connections = await request("app_status");
    if (requested === operation && !busy) {
      const previous = workspace.connections;
      workspace.connections = connections;
      for (const name of Object.keys(apps)) workspace.apps[name] = connections[name].scope;
      if (apps[page] && previous[page].scope_account !== connections[page].scope_account) {
        loadScope(workspace.apps[page]);
      }
      renderConnections();
      updateControls();
    }
  } catch (error) {
    if (apps[page] && requested === operation) showNotice(error.message || String(error));
  } finally {
    polling = false;
  }
}

function messageNode(role, text, pending = false) {
  const user = role === "input";
  const node = make("article", `message${user ? " user" : ""}${pending ? " pending" : ""}`);
  node.append(make("span", "message-address", user ? "你" : "Ohana"), make("p", "bubble", text));
  return node;
}

function scrollToEnd() {
  const canvas = element("conversation-scroll");
  canvas.scrollTop = canvas.scrollHeight;
}

function renderMessages() {
  const messages = workspace?.messages || [];
  const list = element("messages");
  const hasMessages = messages.length > 0 || Boolean(pendingMessage);
  element("welcome").hidden = hasMessages;
  list.hidden = !hasMessages;
  list.replaceChildren(...messages.map((item) => messageNode(item.role, item.text)));
  if (pendingMessage) {
    list.append(messageNode("input", pendingMessage), messageNode("output", "正在生成回复…", true));
  }
  if (hasMessages) scrollToEnd();
}

function renderActivity(target, items, full = false) {
  target.replaceChildren();
  if (!items.length) {
    target.append(make("p", "activity-empty", filter === "all" || !full ? "还没有活动记录。" : "这个分类还没有活动。"));
    return;
  }
  for (const item of items) {
    const row = make("article", "activity-row");
    row.dataset.status = item.status;
    const dot = make("span", "activity-dot");
    dot.setAttribute("aria-hidden", "true");
    const label = make("div", "activity-text");
    label.append(make("strong", "", item.title), make("p", "", item.detail));
    const time = make("time", "activity-time", dateFormat.format(new Date(item.time)));
    time.dateTime = item.time;
    row.append(dot, label);
    if (full) row.append(time);
    else label.append(time);
    target.append(row);
  }
}

function render() {
  if (workspace) {
    const model = workspace.model;
    element("model-label").textContent = model || "离线回显";
    element("model-button").toggleAttribute("data-connected", Boolean(model));
    element("chat-mode-note").textContent = model ? "会话保存在本地" : "离线回显 · 用于调试";
    element("model-description").textContent = model ? `当前配置的模型是 ${model}。` : "当前为离线回显模式。";
    element("conversation-label").textContent = workspace.conversation ? `会话 ${workspace.conversation.slice(0, 8)}` : "";
  } else {
    element("model-label").textContent = "本地模型";
    element("chat-mode-note").textContent = "等待本地工作区";
  }
  renderConnections();
  renderMessages();
  const items = workspace?.activities || [];
  renderActivity(element("recent-activity"), items.slice(0, 7));
  renderActivity(element("all-activity"), filter === "all" ? items : items.filter((item) => item.category === filter), true);
}

for (const button of document.querySelectorAll("[data-page]")) {
  button.addEventListener("click", () => selectPage(button.dataset.page));
}
for (const button of document.querySelectorAll("[data-filter]")) {
  button.addEventListener("click", () => {
    filter = button.dataset.filter;
    for (const option of document.querySelectorAll("[data-filter]")) {
      option.setAttribute("aria-pressed", String(option === button));
    }
    render();
  });
}
for (const button of document.querySelectorAll("[data-prompt]")) {
  button.addEventListener("click", () => {
    editor.value = button.dataset.prompt;
    updateControls();
    editor.focus();
  });
}
for (const button of document.querySelectorAll("[data-close]")) {
  button.addEventListener("click", () => element(button.dataset.close).close());
}

element("chat-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const text = editor.value.trim();
  if (!text || busy || !workspace) return;
  pendingMessage = text;
  editor.value = "";
  renderMessages();
  const sent = await perform("send", { text, conversation: workspace.conversation });
  if ((!sent || workspace.reply_failed) && !editor.value) editor.value = text;
  updateControls();
  if (page === "chat") editor.focus();
});
editor.addEventListener("input", updateControls);
editor.addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing && event.keyCode !== 229) {
    event.preventDefault();
    element("chat-form").requestSubmit();
  }
});
element("new-chat").addEventListener("click", async () => {
  if (await perform("open_chat")) {
    editor.value = "";
    selectPage("chat");
    updateControls();
    editor.focus();
  }
});

groups.addEventListener("input", () => {
  updateGroupCount();
  renderCatalog(true);
});
trackingSearch.addEventListener("input", () => renderCatalog(true));
qqMode.addEventListener("change", renderConnectionForm);
element("connection-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const app = page;
  if (!apps[app] || busy) return;
  const payload = app === "qq" && qqMode.value !== "manual" ? { app, mode: qqMode.value }
    : { app, identifier: identifier.value, secret: secret.value };
  const connected = await perform("connect_app", payload);
  if (connected && page === app) secret.value = "";
});
element("disconnect-app").addEventListener("click", () => {
  if (apps[page]) perform("disconnect_app", { app: page });
});
element("app-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const app = page;
  if (!apps[app] || busy || !workspace) return;
  const payload = { app, groups: groupLines(), private_chats: [...privateChats],
    scope_account: workspace.connections[app].scope_account };
  element("settings-note").textContent = "";
  groups.disabled = true;
  try {
    if (await perform("save_app", payload) && page === app) {
      loadScope(workspace.apps[app]);
      element("settings-note").textContent = "已保存本地配置";
    }
  } finally {
    groups.disabled = false;
  }
});
element("session-button").addEventListener("click", () => {
  element("restore-id").value = workspace?.conversation || "";
  element("restore-error").textContent = "";
  element("session-dialog").showModal();
});
element("restore-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const error = element("restore-error");
  error.textContent = "";
  const conversation = element("restore-id").value.trim();
  if (await perform("restore_chat", { conversation }, (message) => { error.textContent = message; })) {
    element("session-dialog").close();
    editor.value = "";
    selectPage("chat");
    updateControls();
    editor.focus();
  }
});
element("model-button").addEventListener("click", () => element("model-dialog").showModal());
if (!tauri) element("surface-label").textContent = "浏览器预览";
perform("load").then(() => {
  if (apps[page]) loadAppForm();
});
setInterval(refreshConnections, 2500);
