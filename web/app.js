"use strict";

const icons = {
  brand: "M4 6.5 12 3l8 3.5-8 3.5L4 6.5Zm0 5 8 3.5 8-3.5m-16 5 8 3.5 8-3.5",
  tray: "M4 5h16l2 9v4a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2v-4l2-9Zm-2 9h6l1.5 2h5l1.5-2h6",
  list: "M9 6h11M9 12h11M9 18h11M4 6h.01M4 12h.01M4 18h.01",
  clock: "M12 7v5l3 2m6-2a9 9 0 1 1-18 0 9 9 0 0 1 18 0Z",
  pin: "M8 4h8l-1 5 3 3v1H6v-1l3-3-1-5Zm4 9v7",
  check: "m8 12 2.5 2.5L16 9m5 3a9 9 0 1 1-18 0 9 9 0 0 1 18 0Z",
  minus: "M8 12h8m5 0a9 9 0 1 1-18 0 9 9 0 0 1 18 0Z",
  mail: "M4 5h16a1 1 0 0 1 1 1v12a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1V6a1 1 0 0 1 1-1Zm-1 2 9 6 9-6",
  plus: "M12 5v14M5 12h14",
  right: "m9 5 7 7-7 7",
  down: "m5 9 7 7 7-7",
  search: "M15 15l5 5m-3-9a6 6 0 1 1-12 0 6 6 0 0 1 12 0Z",
  briefcase: "M3 8h18v12H3V8Zm6 0V4h6v4M3 13h18m-9-1v3",
  download: "M12 3v12m-4-4 4 4 4-4M4 16v4h16v-4",
  reload: "M20 7v5h-5M4 17v-5h5m11-2a8 8 0 0 0-14-4m-2 8a8 8 0 0 0 14 4",
  users: "M4 19v-1a4 4 0 0 1 4-4h4a4 4 0 0 1 4 4v1M10 10a3 3 0 1 0 0-6 3 3 0 0 0 0 6Zm10 9v-1a4 4 0 0 0-3-3.87M15.5 4.2a3 3 0 0 1 0 5.6",
  user: "M5 19v-1a5 5 0 0 1 5-5h4a5 5 0 0 1 5 5v1M12 11a4 4 0 1 0 0-8 4 4 0 0 0 0 8Z",
  eye: "M2.5 12S6 5.5 12 5.5 21.5 12 21.5 12 18 18.5 12 18.5 2.5 12 2.5 12Zm9.5 2.5a2.5 2.5 0 1 0 0-5 2.5 2.5 0 0 0 0 5Z",
  shield: "M12 3.5 5 6v5.5c0 4 2.8 7.4 7 9 4.2-1.6 7-5 7-9V6l-7-2.5Zm-2.6 8.4 2 2 3.4-4",
  trash: "M5 7h14M10 7V5h4v2m-5.5 0 .8 12h5.4l.8-12",
};

const statuses = {
  pending_assignment: ["待指派評審", "warning"],
  needs_materials: ["待補件", "warning"],
  needs_compliance: ["待合規核查", "error"],
  needs_review: ["待人工覆核", "warning"],
  pending_scores: ["待評分", "info"],
  invalid_scores: ["待更正評分", "error"],
  insufficient_reviews: ["評審人數不足", "warning"],
  pending_deliberation: ["待複議", "warning"],
  awaiting_decision: ["待批核", "info"],
  approved: ["已批核", "success"],
  declined: ["不獲批核", "error"],
};

const queues = [
  { key: "all", label: "全部個案", icon: "list", matches: () => true },
  { key: "active", label: "處理中", icon: "clock", matches: (status) => !["awaiting_decision", "approved", "declined"].includes(status) },
  { key: "awaiting_decision", label: "待批核", icon: "pin", matches: (status) => status === "awaiting_decision" },
  { key: "approved", label: "已批核", icon: "check", matches: (status) => status === "approved" },
  { key: "declined", label: "不獲批核", icon: "minus", matches: (status) => status === "declined" },
];

const tabs = {
  overview: "個案資料",
  review: "評審與批核",
  notice: "通知與派發",
  trace: "可追溯",
  project: "項目管理",
  audit: "操作紀錄",
};

// 系統管理頁：服務端為硬閘（_require_admin／_require_audit_reader），這裡只做入口顯隱，避免一按即 403。
const planRoleChoices = [
  ["operator", "經辦"], ["reviewer", "評審"], ["approver", "主管"], ["finance", "財務"],
];
const adminPages = [
  { key: "members", label: "計劃成員", icon: "users", title: "計劃成員與授權", allowed: () => roleIs("admin") },
  { key: "accounts", label: "賬號管理", icon: "user", title: "賬號管理", allowed: () => roleIs("admin") },
  { key: "grants", label: "個案可見性", icon: "eye", title: "個案可見性白名單", allowed: () => roleIs("admin") },
  { key: "audit", label: "審計鏈", icon: "shield", title: "審計鏈", allowed: () => roleIs("admin", "audit") },
];

const channelLabels = { web: "網上表單", email: "電郵", mail: "電郵", demo: "示範" };
const findingLabels = {
  missing: "欠缺資料", duplicate: "疑似重複", format: "格式問題",
  eligibility: "資格核查", conflict: "潛在利益衝突", anomaly: "異常", inconsistent: "資料不一致",
};
const severityLabels = {
  info: ["提示", "info"], warning: ["警告", "warning"], error: ["需處理", "error"], critical: ["嚴重", "error"],
};
const docLabels = { proposal: "申請書", budget: "預算表", cv: "團隊簡歷", endorsement: "推薦信", demo: "示範影片" };
const auditLabels = {
  intake: "收件", imported: "匯入申請", demo_import: "匯入示範個案", materials_updated: "更新申請資料",
  scores_updated: "更新評分", scores_saved: "更新評分", resolution_recorded: "登記人工覆核",
  decision_recorded: "登記批核結果", decision_signed: "簽發批核結果", project_updated: "更新項目進度",
  reviewer_assigned: "指派評審", conflict_declared: "利益申報", snapshot_backfilled: "回填計劃快照（遷移）",
};

// 全局角色標籤：計劃層角色由 /api/auth/me 的 plan_roles 呈現，這裡只做人可讀的對照。
const roleLabels = {
  admin: "管理員", audit: "審計員", operator: "經辦",
  reviewer: "評審", approver: "主管", finance: "財務",
};

const state = {
  programs: [], cases: [], listReady: false, demoBusy: false, me: null,
  route: null, activeCase: null, caseRequest: 0, registryRequest: 0,
  queue: "all", programFilter: "", statusFilter: "", query: "", rulesOpen: false,
  tab: "overview", editor: null, keepNotice: false, conflictHasConflict: false,
  oidcKnown: null, redirecting: false, adminPlan: "",
};

const content = document.querySelector("#workspace");
const rail = document.querySelector("#queue-nav");
const breadcrumbs = document.querySelector("#breadcrumbs");
const notices = document.querySelector("#notices");
const demoButton = document.querySelector("#load-demo");
const dateTime = new Intl.DateTimeFormat("zh-HK", {
  year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit",
  hourCycle: "h23", timeZone: "Asia/Hong_Kong",
});
const decimal = new Intl.NumberFormat("zh-HK", { maximumFractionDigits: 2 });
const money = new Intl.NumberFormat("zh-HK", { style: "currency", currency: "HKD", currencyDisplay: "code" });
let nextControlId = 0;

function el(tag, className = "", ...children) {
  const element = document.createElement(tag);
  if (className) element.className = className;
  for (const child of children) {
    if (child !== null && child !== undefined) element.append(child);
  }
  return element;
}

function icon(name) {
  const namespace = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(namespace, "svg");
  svg.setAttribute("class", "icon");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("aria-hidden", "true");
  const path = document.createElementNS(namespace, "path");
  path.setAttribute("d", icons[name]);
  svg.append(path);
  return svg;
}

function button(label, action, kind = "secondary", glyph) {
  const control = el("button", `button ${kind}`, glyph ? icon(glyph) : null, label);
  control.type = "button";
  if (action) control.addEventListener("click", action);
  return control;
}

function link(label, href, className = "", glyph) {
  const anchor = el("a", className, glyph ? icon(glyph) : null, label);
  anchor.href = href;
  return anchor;
}

function valueText(value) {
  if (value === undefined || value === null || value === "") return "—";
  if (Array.isArray(value)) return value.length ? value.map(valueText).join("、") : "—";
  if (typeof value === "object") return Object.entries(value).map(([key, item]) => `${key} ${valueText(item)}`).join("、") || "—";
  if (typeof value === "boolean") return value ? "是" : "否";
  return String(value);
}

function timeText(value) {
  if (!value) return "—";
  if (/^\d{4}-\d{2}-\d{2}$/.test(value)) return value;
  const date = new Date(value);
  return Number.isNaN(date.valueOf()) ? value : dateTime.format(date);
}

// P0-05 收件回執：收件時刻按「計劃時區」呈現（不同時區的當地日期可能不同）。
function receiptTime(intake) {
  const value = intake?.received_at;
  if (!value) return "—";
  const zone = intake?.timezone || "Asia/Hong_Kong";
  const at = new Date(value);
  if (Number.isNaN(at.valueOf())) return value;
  try {
    return `${new Intl.DateTimeFormat("zh-HK", {
      dateStyle: "medium", timeStyle: "short", timeZone: zone,
    }).format(at)}（${zone}）`;
  } catch {
    return timeText(value);
  }
}

const deadlineLabels = {
  on_time: "截止前收到", late: "已過截止日",
  no_deadline: "計劃未設定截止日", unknown: "無法判定收件日期",
};

function deadlineText(deadline) {
  if (!deadline) return "—";
  const label = deadlineLabels[deadline.state] || deadline.state || "—";
  return deadline.due
    ? `${label}（截止 ${deadline.due}，${deadline.timezone || "未設定時區"}）`
    : label;
}

function numberText(value) {
  return typeof value === "number" && Number.isFinite(value) ? decimal.format(value) : "—";
}

function statusLabel(code) {
  return statuses[code]?.[0] || code || "未有狀態";
}

function badge(label, tone = "") {
  const dot = el("span", "status-dot");
  dot.setAttribute("aria-hidden", "true");
  return el("span", `status ${tone}`, dot, label);
}

function statusBadge(code) {
  return badge(statusLabel(code), statuses[code]?.[1]);
}

function list(items, className = "plain-list") {
  return el("ul", className, ...items.map((item) => el("li", "", item)));
}

function table(columns, rows, className = "") {
  const cells = columns.map(([label, key]) => {
    const heading = el("th", key, label);
    heading.scope = "col";
    return heading;
  });
  return el("div", "table-wrap", el("table", `data-table ${className}`,
    el("thead", "", el("tr", "", ...cells)),
    el("tbody", "", ...rows.map((row) => el("tr", "", ...row.map((cell, index) => el("td", columns[index][1], cell))))),
  ));
}

function panel(title, body, action = null) {
  return el("section", "panel", el("div", "panel-heading", el("h2", "", title), action), body);
}

function pairs(values, className = "data-pairs") {
  return el("dl", className, ...values.map(([label, value]) => el("div", "", el("dt", "", label),
    el("dd", "", value instanceof Node ? value : valueText(value)))));
}

function programFor(id) {
  return state.programs.find((program) => program.program_id === id);
}

function channelText(channel) {
  return channelLabels[channel] || channel || "—";
}

function casePath(id) {
  return `/api/cases/${encodeURIComponent(id)}`;
}

function caseHref(id) {
  return `#/case/${encodeURIComponent(id)}`;
}

function queueHref(queue) {
  return queue === "all" ? "#/cases" : `#/cases/${queue}`;
}

function safeDecode(text) {
  try { return decodeURIComponent(text); } catch { return ""; }
}

function readRoute() {
  const [view, key] = location.hash.slice(2).split("/");
  if (view === "case" && key) return { view, id: safeDecode(key) };
  if (view === "admin") return { view, page: adminPages.some((page) => page.key === key) ? key : "members" };
  if (view === "new" || view === "mail" || view === "notices") return { view };
  return { view: "list", queue: queues.some((queue) => queue.key === key) ? key : "all" };
}

const TOKEN_KEY = "grantflow.session.token";

function sessionToken() {
  try { return sessionStorage.getItem(TOKEN_KEY) || ""; } catch { return ""; }
}

function setSessionToken(token) {
  try {
    if (token) sessionStorage.setItem(TOKEN_KEY, token);
    else sessionStorage.removeItem(TOKEN_KEY);
  } catch { /* 私隱模式下 storage 不可用，降級為不持久化 */ }
}

async function api(path, options = {}) {
  // 一次組好請求頭：Bearer 令牌與 CSRF 雙提交共用同一個物件；
  // 不可在 try 內重新宣告 headers（內層遮蔽會令 GET 丟失 Authorization）。
  const headers = { Accept: "application/json", ...options.headers };
  if (location.protocol === "https:") headers["X-GrantFlow-Auth"] = "bearer";
  const token = sessionToken();
  if (token && !headers.Authorization) {
    headers.Authorization = `Bearer ${token}`;
    // 反向代理可能覆寫 Authorization；另帶自訂頭供後端同源辨識（仍須有效會話）。
    headers["X-GrantFlow-Token"] = token;
  }
  const method = (options.method || "GET").toUpperCase();
  if (!["GET", "HEAD", "OPTIONS"].includes(method)) {
    const csrf = readCookie("grantflow_csrf");
    if (csrf) headers["X-CSRF-Token"] = csrf;
  }
  let response;
  try {
    response = await fetch(path, { ...options, headers });
  } catch {
    throw new Error("無法連接本機伺服器。請確認程式正在執行後重試。");
  }
  const data = await response.json().catch(() => null);
  if (response.ok) {
    // 204（例如 Cookie 會話的登出）沒有正文：不是錯誤，回 null 由呼叫方處理。
    if (response.status === 204) return null;
    if (data !== null) return data;
  }
  // Bearer 會話失效時清除本機 token，讓下次操作回到登入流程。
  if (response.status === 401 && token) setSessionToken("");
  const detail = data?.detail;
  const description = Array.isArray(detail) ? detail.map((item) => item.msg || valueText(item)).join("。") : detail;
  // 規格 §9：計劃級授權的拒絕要先說清楚是「沒有這個計劃的權限」，再帶伺服器具體原因；
  // CSRF 之類的 403 直接顯示伺服器給的可行指示（那是操作問題，不是權限範圍問題）。
  const forbidden = "無此計劃權限／權限不足";
  const message = response.status === 401
    ? "請先登入：使用管理員發出的賬號與口令；忘記憑據請聯絡系統管理員。"
    : response.status === 403
    ? (description && description.includes("CSRF")
      ? description
      : `${forbidden}：${description || "如需存取該計劃，請聯絡管理員。"}`)
    : response.status === 409
    ? "資料版本已有更新。請重新載入個案，再提交變更。"
    : description || (response.ok ? "伺服器傳回了無法讀取的資料。" : `操作失敗（${response.status}）。請重試。`);
  const error = new Error(message);
  error.status = response.status;
  throw error;
}

function jsonRequest(path, method, body) {
  return api(path, { method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
}

function messageBox(text, tone, action = null) {
  return el("div", `message ${tone}`, el("span", "block-text", text), action);
}

function notice(text, tone = "", keep = false) {
  const dismiss = button("關閉", () => notices.replaceChildren(), "quiet");
  dismiss.setAttribute("aria-label", "關閉通知");
  state.keepNotice = keep;
  notices.replaceChildren(messageBox(text, tone, dismiss));
}

function loading(title, text) {
  const label = el("p", "loading-label", text);
  label.setAttribute("role", "status");
  const placeholder = el("div", "skeleton");
  placeholder.setAttribute("aria-hidden", "true");
  content.setAttribute("aria-busy", "true");
  content.replaceChildren(el("h1", "", title), label, placeholder);
}

function showFailure(title, error, retry) {
  const alert = messageBox(error.message, "error", button("重試", retry));
  alert.setAttribute("role", "alert");
  content.setAttribute("aria-busy", "false");
  content.replaceChildren(el("header", "page-heading", el("h1", "", title)), alert);
}

function renderRail() {
  const links = queues.map((queue) => {
    const anchor = link(queue.label, queueHref(queue.key), "rail-link", queue.icon);
    if (state.route?.view === "list" && queue.key === state.queue) anchor.setAttribute("aria-current", "page");
    if (state.listReady) {
      const count = state.cases.filter((record) => queue.matches(record.status)).length;
      const amount = el("span", "rail-count", String(count));
      amount.setAttribute("aria-label", `${count} 宗`);
      anchor.append(amount);
    }
    return anchor;
  });
  const nodes = [el("span", "rail-label", "個案進度"), ...links];
  // P1-07：通知含申請人聯絡方式與結果內容，reviewer／finance 連入口都不該見（服務端同為硬閘）。
  if (canDispatchNotice()) {
    const noticeLink = link("通知派發", "#/notices", "rail-link", "mail");
    if (state.route?.view === "notices") noticeLink.setAttribute("aria-current", "page");
    nodes.push(el("span", "rail-label", "營運"), noticeLink);
  }
  const adminLinks = adminPages.filter((page) => page.allowed()).map((page) => {
    const anchor = link(page.label, `#/admin/${page.key}`, "rail-link", page.icon);
    if (state.route?.view === "admin" && state.route.page === page.key) anchor.setAttribute("aria-current", "page");
    return anchor;
  });
  if (adminLinks.length) nodes.push(el("span", "rail-label", "系統管理"), ...adminLinks);
  rail.replaceChildren(...nodes);
  rail.querySelector('[aria-current="page"]')?.scrollIntoView({ block: "nearest", inline: "nearest" });
}

function renderBreadcrumbs() {
  const { view } = state.route;
  const home = link("個案登記冊", queueHref(state.queue));
  if (view === "list") {
    const label = el("span", "", "個案登記冊");
    label.setAttribute("aria-current", "page");
    breadcrumbs.replaceChildren(label);
    return;
  }
  if (view === "notices") {
    const page = el("span", "", "通知派發");
    page.setAttribute("aria-current", "page");
    breadcrumbs.replaceChildren(home, icon("right"), page);
    return;
  }
  if (view === "admin") {
    const page = adminPages.find((item) => item.key === state.route.page);
    const current = el("span", "", page?.title || "系統管理");
    current.setAttribute("aria-current", "page");
    breadcrumbs.replaceChildren(home, icon("right"), current);
    return;
  }
  const label = view === "case" ? state.activeCase?.app_id || "個案資料" : view === "new" ? "新增申請" : "匯入電郵";
  const current = el("span", "", label);
  current.setAttribute("aria-current", "page");
  breadcrumbs.replaceChildren(home, icon("right"), current);
}

function viewTitle(title, detail = null, actions = null) {
  return el("header", "page-heading", el("div", "", el("h1", "", title), detail ? el("p", "lead", detail) : null), actions);
}

// 流程進度：讓「整體流程自動化程度」一眼可見（收件→審查→評審→簽發→通知→跟進）。
const STAGE_STEPS = [
  ["收件", null],
  ["審查", ["needs_materials", "needs_compliance", "needs_review"]],
  ["評審", ["pending_assignment", "pending_scores", "invalid_scores", "insufficient_reviews", "pending_deliberation"]],
  ["簽發", ["awaiting_decision"]],
  ["通知", ["approved", "declined"]],
  ["跟進", []],
];

function stageBar(status) {
  const index = Math.max(0, STAGE_STEPS.findIndex(([, statuses]) => statuses && statuses.includes(status)));
  const steps = STAGE_STEPS.map(([label], position) => el("li", `stage ${position < index ? "done" : position === index ? "current" : "todo"}`,
    el("span", "stage-dot", position < index ? "✓" : String(position + 1)), el("span", "stage-label", label)));
  const bar = el("ol", "stage-bar", ...steps);
  bar.setAttribute("aria-label", "流程進度");
  return bar;
}

function metricCards(records) {
  const count = (statuses) => records.filter((record) => statuses.includes(record.status)).length;
  return metricTiles([
    ["全部個案", records.length, ""],
    ["待人工覆核", count(["needs_review", "needs_compliance"]), "warning"],
    ["待簽發", count(["awaiting_decision"]), "info"],
    ["待補件", count(["needs_materials"]), "warning"],
  ]);
}

function cleanTodo(item) {
  return String(item ?? "").replace(/^\[[^\]]+\]\s*/, "");
}

function demoBanner() {
  return el("details", "demo-banner",
    el("summary", "", "本機演示模式", el("span", "hint", "弱口令賬號與批量評分便捷通道已開啟，禁止用於真實評審")),
    el("p", "block-text", "要啟用身份綁定，請以 GRANTFLOW_ENFORCE_IDENTITY=1 啟動。"));
}

// ---------- 精修：得分率條、統一空態、指標卡 ----------
function ratioBar(value, max, tone = "", label = null) {
  const ratio = max > 0 ? Math.min(1, Math.max(0, value / max)) : 0;
  const fill = el("span", `bar-fill ${tone}`);
  fill.style.width = `${(ratio * 100).toFixed(1)}%`;
  const track = el("span", "bar-track", fill);
  track.setAttribute("role", "img");
  track.setAttribute("aria-label", `${numberText(value)} / ${numberText(max)}`);
  return el("span", "bar", track, el("span", "bar-value number", label ?? `${Math.round(ratio * 100)}%`));
}

function emptyBlock(text, hint = null, glyph = "tray") {
  return el("div", "empty-block", el("span", "empty-icon", icon(glyph)), el("p", "muted", text),
    hint ? el("p", "hint", hint) : null);
}

function metricTiles(items) {
  return el("div", "metric-row", ...items.map(([label, value, tone]) =>
    el("div", `metric ${tone || ""} ${value === 0 ? "zero" : ""}`.trim(),
      el("span", "metric-value number", valueText(value)), el("span", "metric-label", label))));
}

function show(...nodes) {
  content.setAttribute("aria-busy", "false");
  // replaceChildren 會把 null/undefined 字符串化成 "null"：先過濾，避免畫面出現字面量。
  content.replaceChildren(...nodes.filter((node) => node !== null && node !== undefined));
}

function selectControl(choices, value, label) {
  const control = el("select");
  for (const [optionValue, optionLabel] of choices) {
    const option = el("option", "", optionLabel);
    option.value = optionValue;
    control.append(option);
  }
  control.value = value;
  if (label) control.setAttribute("aria-label", label);
  return control;
}

function programBanner(program) {
  const details = el("details", "program-banner");
  details.open = state.rulesOpen;
  details.addEventListener("toggle", () => { state.rulesOpen = details.open; });
  const summary = el("summary", "",
    el("div", "program-identity", el("span", "program-icon", icon("briefcase")),
      el("div", "", el("strong", "program-name", program.name),
        el("span", "program-meta number", program.deadline ? `截止 ${timeText(program.deadline)}` : "未設截止日期"))),
    el("span", "program-expand", "計劃準則", icon("down")),
  );
  const rules = [
    ["必填欄位", (program.required_fields || []).map((field) => field.label || field.key)],
    ["附件要求", (program.required_docs || []).map((doc) => {
      const title = docLabels[doc.name] ? `${docLabels[doc.name]}（${doc.name}）` : doc.name;
      return `${title}${doc.required ? " · 必須" : " · 建議"}${doc.doc_type === "any" ? "" : ` · ${doc.doc_type}`}`;
    })],
    ["評審準則", (program.criteria || []).map((criterion) => `${criterion.name} · 滿分 ${criterion.max_score} · 權重 ${criterion.weight}`)],
  ];
  const items = rules.map(([label, values]) => el("div", "", el("h3", "", label),
    values.length ? list(values, "rule-list") : el("p", "hint", "未有設定")));
  details.append(summary, el("div", "program-rules", ...items));
  return details;
}

function registerRows(target, count) {
  const queue = queues.find((item) => item.key === state.queue) || queues[0];
  const query = state.query.trim().toLocaleLowerCase("zh-HK");
  const records = state.cases.filter((record) => queue.matches(record.status)
    && (!state.programFilter || record.program_id === state.programFilter)
    && (!state.statusFilter || record.status === state.statusFilter)
    && (!query || [record.app_id, record.title, record.applicant, record.program_id].some((value) => String(value || "").toLocaleLowerCase("zh-HK").includes(query))));
  count.textContent = `${records.length} 宗個案`;
  if (!records.length) {
    if (isPlanMemberless()) {
      // 沒有任何計劃成員身份時，列表必然是空的：先說清楚下一步，
      // 而不是給一個按下去必定 403 的「新增申請」。
      target.replaceChildren(el("div", "empty-state", el("span", "empty-icon", icon("briefcase")),
        el("h2", "", "尚未加入任何計劃"),
        el("p", "muted", "你的賬號尚未被授予任何資助計劃的存取權，請聯絡管理員加入計劃成員。")));
      return;
    }
    const empty = !state.cases.length;
    const filtered = Boolean(state.query || state.statusFilter || state.programFilter || state.queue !== "all");
    const scoped = empty && Boolean(state.me?.case_scope) && state.me.role !== "admin";
    const actions = el("div", "actions");
    if (empty) {
      actions.append(link("新增申請", "#/new", "button primary", "plus"), button("匯入示範個案", importDemo));
    } else if (filtered) {
      actions.append(button("清除篩選", () => {
        state.statusFilter = "";
        state.programFilter = "";
        state.query = "";
        if (state.queue === "all") {
          renderRegister();
          content.querySelector("[type=search]").focus();
        } else {
          location.hash = queueHref("all");
        }
      }));
    }
    target.replaceChildren(el("div", "empty-state", el("span", "empty-icon", icon("tray")),
      el("h2", "", scoped ? "目前沒有可見個案" : empty ? "登記冊未有個案" : "沒有符合條件的個案"),
      el("p", "muted", scoped
        ? "若機構已啟用個案級授權，請確認本賬號已列入授權表或已獲指派個案；你無權查看的個案不會在此顯示。"
        : empty ? "可用表單登記一宗申請，或匯入一封已儲存的電郵。" : "請調整搜尋字詞或篩選條件。"), actions));
    return;
  }
  const rows = records.map((record) => {
    const identity = [record.app_id, state.programs.length > 1 && !state.programFilter ? record.program_id : null].filter(Boolean).join(" · ");
    return [
      el("div", "", link(record.title || "未命名申請", caseHref(record.id), "case-title"),
        el("span", "id-text", identity), el("span", "mobile-applicant", valueText(record.applicant))),
      valueText(record.applicant), channelText(record.channel), statusBadge(record.status), numberText(record.weighted_total),
    ];
  });
  target.replaceChildren(table([
    ["申請項目", "case-name"], ["申請機構／人", "case-applicant"], ["收件渠道", "case-channel"],
    ["狀態", "case-status"], ["加權總分", "case-score number"],
  ], rows, "case-table"));
}

function renderRegister() {
  const register = el("section", "register");
  register.setAttribute("aria-label", "個案列表");
  const search = el("input");
  search.type = "search";
  search.value = state.query;
  search.placeholder = "搜尋項目、申請人或編號";
  search.setAttribute("aria-label", search.placeholder);
  const statusOptions = Object.keys(statuses).filter((code) => "all" === state.queue || queues.find((queue) => queue.key === state.queue).matches(code));
  const filter = statusOptions.length > 1
    ? selectControl([["", "所有狀態"], ...statusOptions.map((code) => [code, statusLabel(code)])], state.statusFilter, "個案狀態") : null;
  const programSelect = state.programs.length > 1
    ? selectControl([["", "所有計劃"], ...state.programs.map((program) => [program.program_id, program.name])], state.programFilter, "資助計劃") : null;
  const count = el("span", "result-count number");
  count.setAttribute("role", "status");
  const reload = button("重新載入", () => reloadRegistry(reload), "quiet", "reload");
  const rows = el("div");
  search.addEventListener("input", () => { state.query = search.value; registerRows(rows, count); });
  filter?.addEventListener("change", () => { state.statusFilter = filter.value; registerRows(rows, count); });
  programSelect?.addEventListener("change", () => {
    state.programFilter = programSelect.value;
    state.rulesOpen = false;
    renderRegister();
    content.querySelector('[aria-label="資助計劃"]').focus();
  });
  register.append(el("div", "toolbar", el("div", "search-box", icon("search"), search), filter, programSelect, count, reload), rows);
  registerRows(rows, count);
  const program = programFor(state.programFilter) || (state.programs.length === 1 ? state.programs[0] : null);
  const title = queues.find((queue) => queue.key === state.queue).label;
  show(viewTitle(state.queue === "all" ? "申請個案" : title), program ? programBanner(program) : null, metricCards(state.cases), register);
}

async function reloadRegistry(control = null) {
  const request = ++state.registryRequest;
  if (control) control.disabled = true;
  try {
    const [programs, records] = await Promise.all([api("/api/programs"), api("/api/cases")]);
    if (request !== state.registryRequest) return;
    state.programs = programs;
    state.cases = records;
    state.listReady = true;
    if (!programFor(state.programFilter)) state.programFilter = "";
    renderRail();
    renderBreadcrumbs();
    if (state.route.view === "list") renderRegister();
    if (state.route.view === "new" && !control) renderNew();
  } catch (error) {
    if (request !== state.registryRequest) return;
    if (state.route.view === "list" && !state.listReady) showFailure("申請個案", error, reloadRegistry);
    else if (state.route.view === "new" && !state.listReady) showFailure("新增申請", error, reloadRegistry);
    else notice(error.message, "error");
  } finally {
    if (control) control.disabled = false;
  }
}

function demoState(busy) {
  state.demoBusy = busy;
  demoButton.disabled = busy;
  demoButton.lastElementChild.textContent = busy ? "正在匯入…" : "匯入示範個案";
}

async function importDemo(event) {
  if (state.demoBusy) return;
  const control = event.currentTarget;
  control.disabled = true;
  demoState(true);
  try {
    const result = await api("/api/demo", { method: "POST" });
    await reloadRegistry();
    notice(result.added ? `已匯入 ${result.added} 宗示範個案。` : "登記冊已有示範個案。", "");
  } catch (error) {
    notice(error.message, "error");
  } finally {
    demoState(false);
    control.disabled = false;
  }
}

const assessmentFor = (record) => record.assessment || {};
const isFinal = (record) => Boolean(record.decision) || ["approved", "declined"].includes(assessmentFor(record).status);

async function loadCase(id, focus = false, refreshList = false) {
  const request = ++state.caseRequest;
  state.activeCase = null;
  state.editor = null;
  loading("個案資料", "正在載入個案…");
  try {
    const record = await api(casePath(id));
    if (request !== state.caseRequest) return;
    state.activeCase = record;
    state.traceData = null; // 個案內容可能已變動，可追溯物料須重新生成
    if (refreshList) upsertRecord(record);
    renderBreadcrumbs();
    renderCase(focus);
  } catch (error) {
    if (request !== state.caseRequest) return;
    showFailure("個案資料", error, () => loadCase(id, true, refreshList));
  }
}

function filesPanel(record) {
  const rows = (record.documents || []).map((file) => el("div", "", el("div", "line-title", el("strong", "", file.name),
    file.error ? badge("讀取失敗", "error") : null),
    el("p", "line-detail block-text", [file.doc_type, file.error].filter(Boolean).join(" · "))));
  return panel("附件", rows.length ? list(rows, "line-list") : emptyBlock("未有附件。", "在「個案資料」按「補件或修訂」即可上傳檔案。", "tray"));
}

function findingsPanel(record) {
  const findings = record.findings || [];
  const humanCount = findings.filter((finding) => finding.needs_human).length;
  const rows = findings.map((finding) => {
    const [severity, tone] = severityLabels[finding.severity] || [valueText(finding.severity), ""];
    const meta = [findingLabels[finding.finding_type] || finding.finding_type, finding.source, finding.detail].filter(Boolean).join(" · ");
    return el("li", `finding ${tone}`,
      el("div", "finding-head", badge(severity, tone), el("strong", "finding-message", finding.message)),
      meta ? el("p", "finding-meta", meta) : null,
      finding.needs_human ? el("span", "finding-flag", "需人工覆核") : null);
  });
  return panel(`核查發現（${findings.length}）`, rows.length ? list(rows, "finding-list") : emptyBlock("未有核查發現。", "規則引擎未在此個案產生任何核查發現。", "shield"),
    humanCount ? badge(`需人工覆核 ${humanCount} 項`, "warning") : null);
}

function evidencePanel(record, program) {
  const entries = Object.entries(record.extracted?._evidence || {}).filter(([, values]) => Array.isArray(values) && values.length);
  if (!entries.length) return null;
  const groups = entries.map(([key, values]) => {
    const label = program?.required_fields?.find((field) => field.key === key)?.label || key;
    const citations = values.map((evidence) => el("div", "", el("strong", "", valueText(evidence.value)),
      el("p", "line-detail", [evidence.source, evidence.locator].filter(Boolean).join(" · ")),
      evidence.quote ? el("blockquote", "quotation block-text", evidence.quote) : null));
    return el("details", "evidence", el("summary", "", `${label}（${values.length} 項來源）`), list(citations, "line-list"));
  });
  return panel("資料來源與引文", list(groups, "line-list"));
}

function overviewView(record, program) {
  if (state.editor === "materials") return applicationForm(record);
  const fieldLabels = new Map((program?.required_fields || []).map((field) => [field.key, field.label || field.key]));
  const fields = Object.entries(record.fields || {}).filter(([key, value]) => key !== "email" || value !== record.email);
  const basic = [
    ["申請機構／人", record.applicant], ["聯絡電郵", record.email], ["團隊成員", record.team],
    ["回執編號", record.intake?.receipt_id || "—"],
    ["收件時間（計劃時區）", receiptTime(record.intake)], ["收件渠道", channelText(record.channel)],
    ["截止判定", deadlineText(record.deadline)],
    ["規則版本", record.rule_version], ...fields.map(([key, value]) => [fieldLabels.get(key) || key, value]),
  ];
  const materialAction = !isFinal(record) && (!state.me || ["operator", "admin"].includes(state.me.role))
    ? button("補件或修訂", () => openEditor("overview", "materials")) : null;
  return el("div", "split",
    el("div", "stack", findingsPanel(record), evidencePanel(record, program)),
    el("div", "stack", panel("申請內容", pairs(basic), materialAction), filesPanel(record)),
  );
}

function scoreGrid(record, program) {
  const scores = record.scores || [];
  if (!scores.length) return emptyBlock("尚未登記評分。", "評審提交評分後會顯示於此。", "review");
  const names = [...new Set([...(program?.criteria || []).map((criterion) => criterion.name),
    ...scores.flatMap((score) => Object.keys(score.criteria || {}))])];
  const columns = [["評審人", ""], ...names.map((name) => [name, "number"])];
  return table(columns, scores.map((score) => [valueText(score.reviewer), ...names.map((name) => numberText(score.criteria?.[name]))]));
}

// P1-04 角色感知：服務端為硬閘，前端只做對應的界面顯隱；身份取得失敗時保持原有界面。
const roleIs = (...roles) => Boolean(state.me) && roles.includes(state.me.role);
const isReviewer = () => roleIs("reviewer");
// P0-07：服務端角色守衛為硬閘，前端按角色顯示可執行的操作（避免一按即 403）。
const canBulkScore = () => !state.me || state.me.role === "admin";          // 批次評分更正僅 admin
const canResolveCase = () => !state.me || ["operator", "admin"].includes(state.me.role);
const canSignDecision = () => !state.me || ["approver", "admin"].includes(state.me.role);
const canManageAssign = () => !state.me || ["operator", "admin"].includes(state.me.role);
// 通知派發（P1-07）：通知含申請人聯絡方式與結果內容，服務端 ROLE_NOTICE 為硬閘。
const canDispatchNotice = () => !state.me || ["operator", "approver", "admin"].includes(state.me.role);

const assignmentStatusLabels = { assigned: "已指派", declared: "已申報無衝突", submitted: "已評分", recused: "已迴避" };

function assignmentStatusBadge(status) {
  const tone = status === "recused" ? "error" : status === "submitted" ? "success" : "";
  return badge(assignmentStatusLabels[status] || status, tone);
}

function assignmentRows(record) {
  const rows = (record.assignments || []).map((row) => [
    valueText(row.display_name), assignmentStatusBadge(row.status),
    timeText(row.assigned_at), valueText(row.note),
  ]);
  return rows.length ? table([["評審", ""], ["狀態", ""], ["指派時間（香港）", "number"], ["申報說明", ""]], rows)
    : emptyBlock("尚未指派評審。", "指派後評審才能看到此個案並提交評分；未指派或已迴避者一律讀不到個案內容。", "users");
}

function assignmentsPanel(record) {
  const action = !isFinal(record) && canManageAssign() && state.editor !== "assignments"
    ? button("指派評審", () => openEditor("review", "assignments")) : null;
  return panel("評審指派與利益申報", assignmentRows(record), action);
}

async function assignForm(record) {
  let reviewers;
  try {
    reviewers = await api("/api/reviewers");
  } catch (error) {
    return panel("指派評審", messageBox(error.message, "error"), button("返回", closeEditor));
  }
  const choices = reviewers.map((row) => [row.reviewer_id, `${row.display_name}（${row.reviewer_id}）`]);
  if (!choices.length) return panel("指派評審", el("p", "muted", "系統內暫無可指派的評審賬號。"), button("返回", closeEditor));
  const reviewer = selectControl(choices, "");
  return saveForm("指派評審", [field("評審賬號", reviewer, "僅列出啓用中的評審角色賬號；獲指派評審須先申報利益衝突，再各自提交評分。", true)], {
    inCase: true, label: "確認指派", success: "已指派評審。",
    submit: () => jsonRequest(`${casePath(record.id)}/assignments`, "POST",
      { revision: record.revision, reviewer_id: reviewer.value }),
  });
}

function myScoreForm(record, program) {
  const criteria = program?.criteria || [];
  if (!criteria.length) return panel("我的評分", el("p", "muted", "未有此計劃的評分準則。請檢查計劃配置。"), button("返回", closeEditor));
  const mine = (record.scores || []).find((row) => row.reviewer_id === state.me?.account_id) || {};
  const controls = criteria.map((criterion) => [criterion, input("number", mine.criteria?.[criterion.name], {
    required: true, min: 0, max: criterion.max_score, step: "any",
  })]);
  const comment = input("textarea", mine.comment);
  return saveForm("我的評分", [
    el("p", "hint", "評分以你的登入賬號簽署，每位評審獨立提交；提交後可在此修改，再次提交即覆寫。"),
    ...controls.map(([criterion, control]) => field(`${criterion.name}（滿分 ${criterion.max_score}）`, control)),
    field("評審意見（選填）", comment, "", true),
  ], {
    inCase: true, label: "提交評分", success: "已提交本人評分。",
    submit: () => jsonRequest(`${casePath(record.id)}/scores`, "POST", {
      revision: record.revision,
      criteria: Object.fromEntries(controls.map(([criterion, control]) => [criterion.name, control.valueAsNumber])),
      comment: comment.value.trim(),
    }),
  });
}

function conflictForm(record, hasConflict) {
  const note = input("textarea", "");
  const items = hasConflict
    ? [field("申報說明（選填）", note, "申請人身份已匿名；如你知悉與此個案有利益關係，請申報。確認後你會被迴避，已交評分將被移除。", true)]
    : [el("p", "hint", "申請人身份已匿名；服務端亦會按衝突規則自動核對。確認無利益衝突後即可評分。")];
  return saveForm(hasConflict ? "申報利益衝突（迴避）" : "申報無利益衝突", items, {
    inCase: true, label: "確認申報", success: "已記錄利益申報。",
    submit: () => jsonRequest(`${casePath(record.id)}/conflict`, "POST",
      { revision: record.revision, has_conflict: hasConflict, note: note.value.trim() }),
  });
}

function reviewerPanel(record, program) {
  const final = isFinal(record);
  const assignment = (record.assignments || []).find((row) => row.reviewer_id === state.me?.account_id);
  if (!assignment) {
    return panel("我的評審任務", el("p", "muted", final ? "個案已完結。" : "你尚未被指派此個案；如需參與評審，請聯絡經辦安排指派。"));
  }
  const items = [["狀態", assignmentStatusBadge(assignment.status)]];
  if (assignment.note) items.push(["申報說明", assignment.note]);
  const actions = el("div", "actions");
  if (!final && assignment.status !== "recused") {
    if (assignment.status === "assigned") {
      actions.append(button("申報無利益衝突", () => { state.conflictHasConflict = false; openEditor("review", "conflict"); }, "primary"));
      actions.append(button("申報利益衝突（迴避）", () => { state.conflictHasConflict = true; openEditor("review", "conflict"); }));
    } else {
      actions.append(button(record.scores?.length ? "修改我的評分" : "填寫我的評分",
        () => openEditor("review", "my-score"), "primary"));
      actions.append(button("申報利益衝突（撤回評分）", () => { state.conflictHasConflict = true; openEditor("review", "conflict"); }));
    }
  }
  const myRows = (record.scores || []).filter((row) => row.reviewer_id === state.me?.account_id);
  const scoreSummary = myRows.length ? scoreGrid({ scores: myRows }, program)
    : el("p", "muted", assignment.status === "assigned" ? "完成利益申報後即可填寫評分。" : "尚未提交評分。");
  return panel("我的評審任務", el("div", "", pairs(items, "assessment-totals"), scoreSummary), actions);
}

function reviewerNotes(assessment) {
  const notes = [["待辦事項", assessment.todos]].filter(([, items]) => items?.length)
    .map(([label, items]) => el("div", "review-note", el("h3", "", label), list(items)));
  return notes.length ? el("div", "", ...notes) : null;
}

// P1-05 簽發要求：把評委最低人數、已指派（未迴避）與已提交評分在簽發前明示。
// 後端本來已硬擋人數不足，但經辦／主管在界面上只見「不能批核」，不知道尚欠幾人。
function signoffRequirement(record, program) {
  const minimum = Math.max(Number(program?.min_reviewers) || 1, 1);
  // 以評審身份去重：示範/舊個案可能有多行評分，行數不等於評審人數。
  const submitted = new Set((record.scores || [])
    .map((row) => String(row?.reviewer_id || row?.reviewer || "").trim()).filter(Boolean));
  const scored = submitted.size;
  const active = (record.assignments || []).filter((row) => row.status !== "recused").length;
  const missing = Math.max(minimum - scored, 0);
  const holds = assessmentFor(record).holds || [];
  const lines = [
    `評委最低人數：${minimum} 名。`,
    `已指派（未迴避）：${active} 名；已提交評分：${scored} 名。`,
  ];
  if (record.decision) {
    lines.push("個案已簽發，評審記錄已鎖定。");
  } else if (missing && active >= minimum) {
    lines.push(`尚需 ${missing} 名評委提交評分，方可進入簽發。`);
  } else if (!missing && active < minimum) {
    // 已提交評分人數達標但指派不足：先指向真正的卡點（補指派），不要讓
    // 「評分已達標」與「人數未達標」兩句並列出現、互相矛盾。
    lines.push(`已提交評分人數達標，但已指派（未迴避）僅 ${active} 名，少於最低要求；請先在「評審指派與利益申報」補足指派。`);
  } else if (missing) {
    lines.push(`尚欠 ${Math.max(minimum - active, 0)} 個評審指派，且尚需 ${missing} 名評委提交評分，完成後方可進入簽發。`);
  } else {
    lines.push("評分與指派人數均已達最低要求。");
  }
  if (!record.decision && holds.includes("pending_assignment")) {
    lines.push("仍有評審未指派，請先在「評審指派與利益申報」完成指派。");
  }
  const blocking = holds.filter(
    (hold) => !["pending_assignment", "insufficient_reviews", "pending_scores"].includes(hold));
  if (!record.decision && blocking.length) {
    lines.push(`另有 ${blocking.length} 項待處理事項（見上方狀態列），完成後才可簽發。`);
  }
  return { minimum, scored, active, missing, text: lines.join(" ") };
}

function signoffPanel(record, program) {
  const requirement = signoffRequirement(record, program);
  if (record.decision) {
    return panel("簽發要求", el("p", "hint", requirement.text), badge("已簽發", "success"));
  }
  const met = !requirement.missing && requirement.active >= requirement.minimum;
  // 徽章直接講出還欠什麼：欠評分寫「尚欠 N 份評分」，欠指派寫「評審指派不足」。
  const gap = met ? null
    : requirement.scored >= requirement.minimum
      ? `評審指派不足（欠 ${requirement.minimum - requirement.active} 名）`
      : `尚欠 ${requirement.missing} 份評分`;
  return panel("簽發要求", el("p", "hint", requirement.text),
    badge(met ? "人數達標" : gap, met ? "success" : "error"));
}

async function reviewView(record, program) {
  const assessment = assessmentFor(record);
  const final = isFinal(record);
  let editor;
  if (state.editor === "scores") editor = scoresForm(record, program);
  if (state.editor === "resolution") editor = resolutionForm(record);
  if (state.editor === "decision") editor = decisionForm(record, program);
  if (state.editor === "assignments") editor = await assignForm(record);
  if (state.editor === "my-score") editor = myScoreForm(record, program);
  if (state.editor === "conflict") editor = conflictForm(record, state.conflictHasConflict);
  if (isReviewer() && !final) {
    // P1-04 盲評：服務端已隱去他人評分與彙總；評審界面聚焦自身任務與申報。
    return el("div", "stack", editor, reviewerPanel(record, program), assignmentsPanel(record), reviewerNotes(assessment));
  }
  const actionGroup = el("div", "actions");
  if (!final && canBulkScore() && state.editor !== "scores") actionGroup.append(button(record.scores?.length ? "編輯評分" : "填寫評分", () => openEditor("review", "scores")));
  const canResolve = (assessment.holds || []).some((hold) => ["needs_review", "pending_deliberation"].includes(hold))
    || (!record.resolution && (record.findings || []).some((finding) => finding.needs_human));
  if (!final && canResolve && canResolveCase() && state.editor !== "resolution") actionGroup.append(button("登記人工覆核", () => openEditor("review", "resolution")));
  const canDecide = assessment.approval_allowed || assessment.decline_allowed;
  if (!final && canDecide && canSignDecision() && state.editor !== "decision") actionGroup.append(button("作出批核", () => openEditor("review", "decision"), "primary"));
  const totals = [["加權總分（滿分 100）", numberText(assessment.weighted_total)], ["評分差距", numberText(assessment.spread)]];
  const weighted = typeof assessment.weighted_total === "number" ? assessment.weighted_total : null;
  const gauge = weighted === null ? null
    : el("div", "score-gauge", ratioBar(weighted, 100, "", numberText(weighted)));
  const notes = [
    ["待辦事項", assessment.todos], ["評分提示", assessment.flags], ["評分問題", assessment.validation_errors],
  ].filter(([, items]) => items?.length).map(([label, items]) => el("div", "review-note", el("h3", "", label), list(items.map(cleanTodo))));
  if (assessment.comments?.length) notes.push(el("div", "review-note", el("h3", "", "評審意見"), list(assessment.comments.map((entry) =>
    el("div", "", el("strong", "", valueText(entry.reviewer)), el("p", "block-text", valueText(entry.comment)))), "line-list")));
  const summary = panel("評審摘要", el("div", "", pairs(totals, "assessment-totals"), gauge, ...notes), actionGroup);
  const resolution = record.resolution ? panel("人工覆核記錄", pairs([["登記人", record.resolution.actor], ["覆核理由", record.resolution.reason]])) : null;
  const decision = record.decision ? panel("批核記錄", pairs([
    ["結果", statusLabel(record.decision.outcome)], ["登記人", record.decision.actor], ["理由", record.decision.reason],
  ])) : null;
  const resultNotice = assessment.notice ? panel("結果通知稿", el("p", "block-text", assessment.notice)) : null;
  // 簽發後解除盲評：評審角色改見全量評分與加權總分（服務端已放行），但不出現簽發／更正按鈕。
  const signoff = isReviewer() ? null : signoffPanel(record, program);
  return el("div", "stack", editor, summary, signoff, panel("個別評分", scoreGrid(record, program)), assignmentsPanel(record), resolution, decision, resultNotice);
}

const projectStatusLabels = {
  pending: "待完成", done: "已完成", overdue: "已逾期", submitted: "已提交", received: "已提交",
  scheduled: "待發放", paid: "已發放", partial: "部分發放",
};

function projectStatus(status, fallback = "pending") {
  const code = status || fallback;
  const tone = ["done", "paid", "submitted", "received"].includes(code) ? "success" : code === "overdue" ? "error" : "";
  return badge(projectStatusLabels[code] || code, tone);
}

function moneyText(value) {
  return typeof value === "number" && Number.isFinite(value) ? money.format(value) : "—";
}

function projectView(record) {
  const approved = record.decision?.outcome === "approved" || assessmentFor(record).status === "approved";
  if (!approved) return panel("項目管理", el("p", "muted", "個案獲批後，可在此登記里程碑、資助發放和定期報告。"));
  if (state.editor === "project") return projectForm(record);
  const project = record.project || {};
  const funding = project.funding || {};
  const actions = el("div", "actions", button("更新項目進度", () => openEditor("project", "project"), "primary"),
    link("下載管理報告", `${casePath(record.id)}/report`, "button secondary", "download"));
  const alerts = project.alerts?.length ? list(project.alerts) : el("p", "muted", "未有進度預警。");
  const summary = panel("資助發放概況", el("div", "", pairs([
    ["計劃發放", moneyText(funding.scheduled)], ["實際已發放", moneyText(funding.paid)],
  ], "assessment-totals"), el("div", "review-note", el("h3", "", "進度預警"), alerts)), actions);
  const tables = [
    ["里程碑", project.milestones, [["里程碑", ""], ["到期日", "number"], ["進度", ""]], (row) => [
      valueText(row.name), timeText(row.due), projectStatus(row.status),
    ]],
    ["資助發放", project.disbursements, [["款項", ""], ["發放期限", "number"], ["計劃發放", "number"], ["已發放", "number"], ["發放日期", "number"], ["進度", ""]], (row) => [
      valueText(row.name), timeText(row.due), moneyText(row.amount), moneyText(row.paid_amount), timeText(row.paid_at),
      projectStatus(row.overdue ? "overdue" : row.status, row.paid_at ? "paid" : "scheduled"),
    ]],
    ["定期報告", project.periodic_reports, [["報告", ""], ["到期日", "number"], ["提交日期", "number"], ["進度", ""]], (row) => [
      valueText(row.name), timeText(row.due), timeText(row.submitted_at), projectStatus(row.status, row.submitted_at ? "submitted" : "pending"),
    ]],
  ];
  return el("div", "stack", summary, ...tables.map(([title, rows, columns, render]) => panel(title,
    rows?.length ? table(columns, rows.map(render)) : emptyBlock("未有記錄。", null, "project"))));
}

const severityTone = { info: "info", warning: "warning", error: "error", critical: "error" };
const levelLabel = { refuse: "拒絕", degrade: "降級覆核", note: "提示" };
const levelTone = { refuse: "error", degrade: "warning", note: "info" };

function evidenceCards(data) {
  const cards = data.cards || [];
  if (!cards.length) return el("p", "muted", "此個案沒有可生成依據卡的核查發現。");
  const rows = cards.map((card) => {
    const basis = (card.basis || []).map((item) => el("div", "", el("strong", "", valueText(item.source || item.locator || "原始數據")),
      item.quote ? el("blockquote", "quotation block-text", item.quote) : null,
      item.value ? el("p", "line-detail", `結構化值：${valueText(item.value)}`) : null));
    return el("details", "evidence",
      el("summary", "", badge(card.rank_label || "依據", severityTone[card.severity] || ""), " ", valueText(card.claim)),
      el("div", "stack",
        el("p", "", el("strong", "", "理由："), valueText(card.rationale)),
        card.imputed ? el("p", "line-detail", `推斷標記：${valueText(card.imputed_note)}`) : null,
        basis.length ? list(basis, "line-list") : null));
  });
  return panel("判定依據卡", list(rows, "line-list"),
    el("span", "hint", `${cards.length} 張 · 規則生成、零模型`));
}

function complianceView(data) {
  const report = data.compliance || {};
  const hits = report.hits || [];
  const rows = hits.map((hit) => el("div", "", el("div", "line-title",
    badge(levelLabel[hit.level] || hit.level, levelTone[hit.level] || ""), valueText(hit.rule)),
  el("p", "line-detail", valueText(hit.basis)),
  hit.excerpt ? el("blockquote", "quotation block-text", hit.excerpt) : null));
  const summary = [
    ["是否建議拒絕", valueText(report.refuse)], ["需人工覆核", valueText(report.needs_human)],
  ];
  return panel("合規三級分級", el("div", "stack", pairs(summary, "assessment-totals"),
    rows.length ? list(rows, "line-list") : el("p", "muted", "本層未命中任何規則。"),
    el("p", "line-detail", report.coverage_statement || "")),
  el("span", "hint", `${hits.length} 條命中`));
}

function scoreView(data) {
  const score = data.deterministic_score || {};
  if (score.withheld) {
    return panel("確定性評分", el("p", "line-detail", valueText(score.note || "確定性評分由全部暫存評分聚合而成，簽發前不對評委顯示。")),
      el("span", "hint", "簽發後顯示"));
  }
  const steps = score.steps || [];
  const rows = steps.map((step) => [valueText(step.name), numberText(step.score), numberText(step.max_score),
    numberText(step.weight), numberText(step.contribution),
    typeof step.score === "number" && typeof step.max_score === "number" && step.max_score > 0
      ? ratioBar(step.score, step.max_score)
      : "—"]);
  const tableNode = steps.length ? table([
    ["維度", ""], ["原始分", "numeric"], ["滿分", "numeric"], ["歸一化權重", "numeric"], ["百分制貢獻", "numeric"], ["得分率", "bar"],
  ], rows) : emptyBlock("沒有可評分的維度。", null, "review");
  const total = score.total === null || score.total === undefined ? "不完整（缺維度）" : numberText(score.total);
  return panel("確定性評分", el("div", "stack", pairs([
    ["總分", total], ["缺失維度", valueText(score.missing)],
    ["評分來源", valueText(data.score_source)], ["權重模式", valueText(score.weights?.mode)],
  ], "assessment-totals"), tableNode,
    score.weights?.issues?.length ? el("p", "line-detail", `權重提示：${valueText(score.weights.issues)}`) : null),
  el("span", "hint", "零模型 · 缺維度不補零"));
}

function evalView(data) {
  const verdicts = data.verdicts || [];
  if (!verdicts.length) return null;
  const rows = verdicts.map((verdict) => [valueText(verdict.trace_id),
    badge(verdict.rule_pass ? "規則通過" : "規則未過", verdict.rule_pass ? "success" : "error"),
    valueText((verdict.rules || []).map((rule) => rule.name).join("、")),
    valueText(verdict.judge?.available ? verdict.judge.verdict : "不可用")]);
  return panel("Trace 評測", el("div", "stack", table([
    ["Trace", ""], ["規則判據", ""], ["檢查項", ""], ["Judge", ""],
  ], rows), el("p", "line-detail", "以規則判據為準；Judge 僅為附加訊號，失敗不影響規則結論。")),
  el("span", "hint", `${verdicts.length} 條`));
}

function traceabilityPanels(data) {
  return el("div", "stack", evidenceCards(data), complianceView(data), scoreView(data), evalView(data));
}

function traceabilityView(record) {
  const holder = el("div", "stack", el("p", "muted", "正在生成依據卡與合規分級…"));
  if (state.traceData?.id === record.id) {
    holder.replaceChildren(traceabilityPanels(state.traceData.data));
    return holder;
  }
  state.traceRequest = (state.traceRequest || 0) + 1;
  const request = state.traceRequest;
  api(`${casePath(record.id)}/traceability`).then((data) => {
    if (request !== state.traceRequest || record.id !== state.activeCase?.id) return;
    state.traceData = { id: record.id, data };
    holder.replaceChildren(traceabilityPanels(data));
  }).catch((error) => {
    if (request !== state.traceRequest) return;
    holder.replaceChildren(panel("可追溯物料", el("p", "message error", `載入失敗：${valueText(error.message || error)}`)));
  });
  return holder;
}

function auditView(record) {
  const rows = [...(record.audit || [])].reverse();
  return panel("個案操作紀錄", rows.length ? table([
    ["時間（香港）", "number"], ["操作", ""], ["操作者", ""], ["詳情", ""],
  ], rows.map((entry) => [timeText(entry.ts), valueText(auditLabels[entry.action] || entry.action), valueText(entry.actor),
    el("span", "block-text", valueText(entry.detail))])) : emptyBlock("未有操作紀錄。", "此個案的每一次操作都會在此留痕。", "audit"));
}

// ---------- P1-07/P1-08：個案「通知與派發」分頁、派發佇列與批次預覽 ----------

const noticeLabels = {
  queued: ["排隊中", ""], sending: ["發送中", ""], sent: ["已寄出", "success"],
  retry_wait: ["重試中", "warning"], dead: ["死信", "error"],
  bounced: ["已退信", "error"], cancelled: ["已取消", ""],
};
// 單次批次請求上限：與 app.py 的 BatchNoticeInput（case_ids 最多 50 筆）一致。
const BATCH_LIMIT = 50;
const BATCH_LIMIT_MESSAGE = `一次最多可派發 ${BATCH_LIMIT} 宗個案，請減少選取。`;

function noticeStateLabel(code) {
  return noticeLabels[code]?.[0] || valueText(code === undefined || code === null ? "" : code);
}

function noticeStatusBadge(code) {
  const [label, tone] = noticeLabels[code] || [code, ""];
  return badge(label, tone);
}

function recipientText(recipients, kind) {
  return (recipients || []).filter((row) => row.kind === kind).map((row) => row.address).join("、");
}

// container 有值時就地重繪（「重新載入」與各操作後回到清單都在同一個節點內，不會層層嵌套）。
async function noticeView(record, container = null) {
  const holder = container || el("div", "stack");
  // 與服務端 build_draft 的簽發判定一致：有簽發記錄且有時間才可派發。
  const signed = Boolean(record.decision?.at);
  if (container) holder.replaceChildren(el("p", "loading-label", "正在載入通知記錄…"));
  try {
    const data = await api(`${casePath(record.id)}/notifications`);
    const items = data.items || [];
    holder.replaceChildren();
    holder.append(
      panel("通知與派發",
        el("div", "stack",
          el("p", "hint",
            "正式通知只會發給申請人電郵與計劃副本；本機示範為檔案型 outbox，不會對外寄出。"),
          items.length ? table(
            [["建立時間", "number"], ["狀態", ""], ["主旨", ""], ["嘗試", "number"], ["操作", ""]],
            items.map((row) => [
              timeText(row.created_at), noticeStatusBadge(row.state),
              valueText(row.subject), numberText(row.attempts),
              el("div", "actions",
                // 重送：死信、已取消與已登記退信都可重排（與服務端 requeue 的可重排狀態一致）。
                ["dead", "cancelled", "bounced"].includes(row.state)
                  ? button("重送", () => noticeAction(record, row.id, "retry", holder)) : null,
                row.state === "sent" || row.state === "dead"
                  ? button("登記退信", () => noticeReason(record, row.id, "bounce", holder)) : null,
                ["queued", "retry_wait"].includes(row.state)
                  ? button("取消", () => noticeReason(record, row.id, "cancel", holder)) : null),
            ]))
            : el("p", "muted", "尚未派發。"),
          // 未簽發就沒有可派發的草稿：先講清楚，不給一按即 409 的按鈕。
          signed ? button("預覽並派發", () => previewNotice(record, holder), "primary")
            : el("p", "hint", "個案簽署後才能派發。")),
        // 背景 worker 非同步寄送：就地重新整理即可看到最新的寄出／重試狀態。
        button("重新載入", () => noticeView(record, holder), "secondary")));
  } catch (error) {
    holder.replaceChildren(messageBox(error.message, "error",
      button("重試", () => noticeView(record, holder))));
  }
  return holder;
}

async function previewNotice(record, holder) {
  try {
    const data = await api(`${casePath(record.id)}/notice-preview`);
    const draft = data.draft || { recipients: [], subject: "", body: "" };
    const blockers = data.blockers || [];
    const previewPanel = panel("派發預覽",
      el("div", "stack",
        pairs([
          ["收件人", recipientText(draft.recipients, "applicant")],
          ["副本", recipientText(draft.recipients, "cc")],
          ["主旨", draft.subject],
        ], "assessment-totals"),
        blockers.length ? messageBox(blockers.join("；"), "error") : null,
        blockers.length ? null : el("p", "block-text", draft.body),
        el("div", "actions",
          button("返回", () => noticeView(record, holder), "secondary"),
          blockers.length ? null : button("確認派發", () => confirmNotice(record, holder), "primary"))));
    holder.replaceChildren(previewPanel);
  } catch (error) {
    holder.replaceChildren(messageBox(error.message, "error"));
  }
}

async function confirmNotice(record, holder) {
  try {
    const data = await jsonRequest(`${casePath(record.id)}/notifications`, "POST", {});
    // 重複確認時回傳既有通知：講出它現在的狀態，不要一律說「在佇列中」。
    notices.replaceChildren(messageBox(
      data.created ? "通知已排入派發佇列。"
        : `已有通知（${noticeStateLabel(data.notification?.state)}），未重複建立。`, "success"));
    await noticeView(record, holder);
  } catch (error) {
    notices.replaceChildren(messageBox(error.message, "error"));
  }
}

async function noticeAction(record, id, action, holder) {
  // 重送會真的再寄一次：先讓操作者確認，避免誤點造成重複寄信。
  if (!window.confirm("確定重送此通知？")) return;
  try {
    await jsonRequest(`/api/notifications/${encodeURIComponent(id)}/${action}`, "POST", {});
    notices.replaceChildren(messageBox("通知已更新。", "success"));
    await noticeView(record, holder);
  } catch (error) {
    notices.replaceChildren(messageBox(error.message, "error"));
  }
}

async function noticeReason(record, id, action, holder) {
  const reason = input("textarea", "", { required: true });
  const label = action === "bounce" ? "退信原因" : "取消原因";
  const form = panel(action === "bounce" ? "登記退信" : "取消通知",
    el("div", "stack",
      field(label, reason),
      el("div", "actions",
        button("返回", () => noticeView(record, holder), "secondary"),
        button("確認", async () => {
          // 原因不得為空白：服務端只擋長度，空白字串會落到業務層錯誤。
          if (!reason.value.trim()) {
            notices.replaceChildren(messageBox(`請填寫${label}。`, "error"));
            reason.focus();
            return;
          }
          try {
            await jsonRequest(`/api/notifications/${encodeURIComponent(id)}/${action}`, "POST",
              { reason: reason.value.trim() });
            notices.replaceChildren(messageBox("通知已更新。", "success"));
            await noticeView(record, holder);
          } catch (error) {
            notices.replaceChildren(messageBox(error.message, "error"));
          }
        }, "primary"))));
  holder.replaceChildren(form);
}

async function renderNotices() {
  const route = state.route;
  const loadingLabel = el("p", "loading-label", "正在載入待派發個案…");
  loadingLabel.setAttribute("role", "status");
  show(viewTitle("通知派發", "已簽發個案在此核對收件人與內容後派發。",
    button("重新載入", () => renderNotices(), "secondary")), loadingLabel);
  try {
    // 兩支佇列查詢可並行：通知資料表由 create_app 在啟動時建好，讀取路徑不再執行 DDL，
    // 不會出現「database is locked」。
    const [pending, records] = await Promise.all([
      api("/api/notifications/pending"), api("/api/notifications?limit=50")]);
    if (state.route !== route) return;            // 載入期間已切換頁面：不要覆寫當前畫面
    const selected = new Set();
    const boxes = [];
    const limitHint = el("p", "hint", `最多可選 ${BATCH_LIMIT} 宗個案；已達上限，取消選取後可再選。`);
    limitHint.hidden = true;
    // 佇列一次可載入 200 宗，但批次 API 上限 50：達到上限就停用未選取的核取方塊。
    function syncSelectionLimit() {
      const full = selected.size >= BATCH_LIMIT;
      for (const [caseId, box] of boxes) box.disabled = full && !selected.has(caseId);
      limitHint.hidden = !full;
    }
    const rows = (pending.items || []).map((row) => {
      const check = input("checkbox");
      check.setAttribute("aria-label", `選取 ${row.app_id}`);
      check.addEventListener("change", () => {
        if (check.checked) selected.add(row.case_id); else selected.delete(row.case_id);
        syncSelectionLimit();
      });
      boxes.push([row.case_id, check]);
      return [check, valueText(row.app_id), valueText(row.title),
        valueText(row.applicant), timeText(row.decided_at)];
    });
    const pendingTable = rows.length
      ? table([["選取", ""], ["申請編號", ""], ["項目", ""], ["申請人", ""], ["簽發時間", "number"]], rows)
      : el("div", "stack", el("p", "muted", "沒有待派發的個案。"),
        el("p", "hint", "個案完成人工簽發後會出現在這裡；請先在個案「評審與批核」完成簽發。"));
    const history = (records.items || []).length
      ? table([["建立時間", "number"], ["申請編號", ""], ["狀態", ""], ["主旨", ""], ["嘗試", "number"]],
        records.items.map((row) => [timeText(row.created_at), valueText(String(row.case_id || "").slice(0, 8)),
          noticeStatusBadge(row.state), valueText(row.subject), numberText(row.attempts)]))
      : el("div", "stack", el("p", "muted", "尚無派發記錄。"),
        el("p", "hint", "派發後的每一次嘗試與狀態變更都會記錄在這裡。"));
    show(viewTitle("通知派發", "已簽發個案在此核對收件人與內容後派發。",
      el("div", "actions",
        button("重新載入", () => renderNotices(), "secondary"),
        button("批次預覽", () => batchPreview([...selected]), "primary"))),
      panel("待派發", el("div", "stack", limitHint, pendingTable)),
      panel("最近派發記錄", history));
  } catch (error) {
    if (state.route !== route) return;
    showFailure("通知派發", error, () => renderNotices());
  }
}

async function batchPreview(caseIds) {
  if (!caseIds.length) {
    notices.replaceChildren(messageBox("請先選取至少一宗個案。", "error"));
    return;
  }
  if (caseIds.length > BATCH_LIMIT) {
    notices.replaceChildren(messageBox(BATCH_LIMIT_MESSAGE, "error"));
    return;
  }
  const route = state.route;
  try {
    const data = await jsonRequest("/api/notifications/preview", "POST", { case_ids: caseIds });
    if (state.route !== route) return;            // 已切換頁面：不要覆寫當前畫面
    // 逐案以 blockers 判斷可否派發：blocked 列可能仍帶 status "ok"，一律只看 blockers。
    const cards = (data.results || []).map((item) => {
      const blockers = item.blockers || [];
      const draft = item.draft || { recipients: [], subject: "", body: "" };
      return panel(`${item.app_id || item.case_id} · ${draft.subject || "無法預覽"}`,
        el("div", "stack",
          pairs([
            ["收件人", recipientText(draft.recipients, "applicant")],
            ["副本", recipientText(draft.recipients, "cc")],
          ], "assessment-totals"),
          blockers.length ? messageBox(blockers.join("；"), "error") : el("p", "block-text", draft.body)));
    });
    const confirm = button("確認派發", async () => {
      // 防守：即使批次預覽已被繞過，也不要送出超過上限的清單（服務端 422 只有英文訊息）。
      if (caseIds.length > BATCH_LIMIT) {
        notices.replaceChildren(messageBox(BATCH_LIMIT_MESSAGE, "error"));
        return;
      }
      try {
        const result = await jsonRequest("/api/notifications/dispatch", "POST", { case_ids: caseIds });
        if (state.route !== route) return;        // 已切換頁面：不要蓋掉別的頁面或留下過期提示
        const summary = (result.results || []).map((item) => {
          const outcome = item.status === "created" ? "已排入佇列"
            : item.status === "duplicate" ? `已有通知（${noticeStateLabel(item.notification?.state)}），未重複建立`
            : item.status === "blocked" ? `已阻斷：${(item.blockers || []).join("；") || "原因未提供"}`
            : valueText(item.status);
          return `${String(item.case_id || "").slice(0, 8)}：${outcome}`;
        }).join("；");
        notices.replaceChildren(messageBox(summary, "success"));
        renderNotices();
      } catch (error) {
        notices.replaceChildren(messageBox(error.message, "error"));
      }
    }, "primary");
    show(viewTitle("批次派發預覽", "逐案核對後確認；已存在者不會重複建立。",
      el("div", "actions",
        button("返回", () => renderNotices(), "secondary"),
        confirm)),
      el("div", "stack", ...cards));
  } catch (error) {
    if (state.route !== route) return;
    notices.replaceChildren(messageBox(error.message, "error"));
  }
}

function renderCase(focus = false) {
  const record = state.activeCase;
  const program = programFor(record.program_id);
  const assessment = assessmentFor(record);
  const header = el("header", "page-heading case-heading",
    el("div", "case-heading-main", el("p", "heading-meta", el("span", "id-text", record.app_id), el("span", "hint", program?.name || record.program_id)),
      el("h1", "", record.title || "未命名申請"), record.applicant ? el("p", "muted", record.applicant) : null),
    el("div", "actions",
      link("下載回執", `${casePath(record.id)}/receipt?format=text`, "button secondary", "download"),
      link("下載評審包", `${casePath(record.id)}/pack`, "button secondary", "download")));
  const holds = [...new Set(assessment.holds || [])];
  const statusbar = el("div", "case-statusbar",
    el("div", "status-line", el("span", "status-label", "個案狀態"), statusBadge(assessment.status)),
    el("div", "status-line", el("span", "status-label", "待處理事項"),
      ...(holds.length ? holds.map(statusBadge) : [el("span", "hint", "無")])),
    stageBar(assessment.status));
  const tabsList = el("div", "tabs");
  tabsList.setAttribute("role", "tablist");
  tabsList.setAttribute("aria-label", "個案分頁");
  // 通知分頁按角色過濾：reviewer／finance 看不到派發入口；已選分頁若不可用則回退總覽。
  const availableTabs = Object.fromEntries(
    Object.entries(tabs).filter(([key]) => key !== "notice" || canDispatchNotice()));
  if (!availableTabs[state.tab]) state.tab = "overview";
  const keys = Object.keys(availableTabs);
  function selectTab(key) {
    state.tab = key;
    state.editor = null;
    renderCase();
    document.getElementById(`case-tab-${key}`).focus();
  }
  for (const key of keys) {
    const control = button(availableTabs[key], () => selectTab(key));
    control.className = "tab";
    control.id = `case-tab-${key}`;
    control.setAttribute("role", "tab");
    control.setAttribute("aria-selected", String(state.tab === key));
    if (state.tab === key) control.setAttribute("aria-controls", "case-panel");
    control.tabIndex = state.tab === key ? 0 : -1;
    tabsList.append(control);
  }
  tabsList.addEventListener("keydown", (event) => {
    const at = keys.indexOf(state.tab);
    const next = { ArrowLeft: (at + keys.length - 1) % keys.length, ArrowRight: (at + 1) % keys.length, Home: 0, End: keys.length - 1 }[event.key];
    if (next !== undefined) { event.preventDefault(); selectTab(keys[next]); }
  });
  // noticeView 的第二個參數是「就地重繪」的容器；分頁渲染只傳個案，避免把 program 當容器。
  const views = { overview: overviewView, review: reviewView, notice: (item) => noticeView(item),
    trace: traceabilityView, project: projectView, audit: auditView };
  const tab = state.tab;
  const view = views[tab](record, program);
  const pending = view && typeof view.then === "function";
  // 非同步編輯器（例如「指派評審」要先載入可指派名單）先渲染載入態，
  // 完成後才替換內容；直接 append Promise 會變成 "[object Promise]" 而擋住整個流程。
  const body = el("div", "case-panel", pending ? el("p", "loading-label", "正在載入…") : view);
  body.id = "case-panel";
  body.setAttribute("role", "tabpanel");
  body.setAttribute("aria-labelledby", `case-tab-${tab}`);
  body.tabIndex = 0;
  show(header, statusbar, tabsList, body);
  if (pending) {
    view.then((node) => {
      if (!node || state.tab !== tab || state.activeCase?.id !== record.id) return;
      body.replaceChildren(node);
      content.querySelector("form")?.querySelector("input, select, textarea")?.focus();
    }).catch((error) => {
      if (state.tab !== tab || state.activeCase?.id !== record.id) return;
      body.replaceChildren(panel("載入失敗", messageBox(valueText(error.message || error), "error"),
        button("重試", () => renderCase())));
    });
  }
  if (focus) content.focus();
}

function openEditor(tab, editor) {
  state.tab = tab;
  state.editor = editor;
  renderCase();
  content.querySelector("form")?.querySelector("input, select, textarea")?.focus();
}

function closeEditor() {
  state.editor = null;
  renderCase();
  document.getElementById(`case-tab-${state.tab}`).focus();
}

function input(type = "text", value = "", options = {}) {
  const control = el(type === "textarea" ? "textarea" : "input");
  if (type !== "textarea") control.type = type;
  if (type !== "file") control.value = value ?? "";
  for (const [key, setting] of Object.entries(options)) control[key] = setting;
  return control;
}

function field(label, control, hint = "", fullWidth = false) {
  control.id = `field-${++nextControlId}`;
  const caption = el("label", "field-label", label);
  caption.htmlFor = control.id;
  const help = hint ? el("p", "hint", hint) : null;
  if (help) {
    help.id = `${control.id}-hint`;
    control.setAttribute("aria-describedby", help.id);
  }
  return el("div", fullWidth ? "field full" : "field", caption, control, help);
}

function upsertRecord(record) {
  const summary = {
    id: record.id, app_id: record.app_id, program_id: record.program_id, title: record.title,
    applicant: record.applicant, channel: record.channel, revision: record.revision,
    status: assessmentFor(record).status, weighted_total: assessmentFor(record).weighted_total,
  };
  const index = state.cases.findIndex((existing) => existing.id === record.id);
  if (index >= 0) state.cases[index] = summary;
  else state.cases.unshift(summary);
  renderRail();
}

function saveForm(title, items, options) {
  const form = el("form", "form-layout", ...items);
  const errors = el("div");
  errors.setAttribute("role", "alert");
  const submit = button(options.label, null, "primary");
  submit.type = "submit";
  const cancel = options.inCase ? button("取消", closeEditor) : link("返回個案登記冊", queueHref(state.queue), "button secondary");
  form.append(errors, el("div", "actions", submit, cancel));
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (submit.disabled) return;
    const activeRoute = state.route;
    const controls = [...form.querySelectorAll("input, select, textarea, button")].filter((control) => !control.disabled);
    errors.replaceChildren();
    try {
      const request = options.submit();
      controls.forEach((control) => { control.disabled = true; });
      form.setAttribute("aria-busy", "true");
      submit.textContent = "正在儲存…";
      const record = await request;
      upsertRecord(record);
      if (state.route === activeRoute) {
        if (activeRoute.view === "case") {
          state.activeCase = record;
          state.traceData = null; // 提交評分／簽批後物料已過期
          state.editor = null;
          renderBreadcrumbs();
          renderCase(true);
          notice(options.success);
        } else {
          notice(options.success, "", true);
          location.hash = caseHref(record.id);
        }
      } else {
        if (state.route.view === "list" && state.listReady) renderRegister();
        notice(options.success);
      }
    } catch (error) {
      const reload = error.status === 409 && activeRoute.view === "case" ? button("重新載入個案", () => {
        notice("已放棄表單內未儲存的變更。", "warning");
        loadCase(activeRoute.id, true, true);
      }) : null;
      errors.replaceChildren(messageBox(error.message, "error", reload));
    } finally {
      controls.forEach((control) => { control.disabled = false; });
      form.setAttribute("aria-busy", "false");
      submit.textContent = options.label;
    }
  });
  const section = panel(title, form);
  section.classList.add("form-panel");
  return section;
}

function stringList(value) {
  return value.split(/[\n,，]/).map((item) => item.trim()).filter(Boolean);
}

function applicationFieldControls(program, existing, email) {
  const editors = [];
  const items = [];
  for (const rule of program?.required_fields || []) {
    const current = existing[rule.key];
    if (rule.key === "email" && (current === undefined || current === email.value)) {
      editors.push([rule.key, () => email.value.trim()]);
      continue;
    }
    const kind = rule.ftype === "list" || rule.key === "description" || String(current || "").includes("\n") ? "textarea" : "text";
    const value = Array.isArray(current) ? current.join("\n") : current;
    const editor = input(kind, value, { inputMode: rule.ftype === "number" ? "decimal" : rule.ftype === "email" ? "email" : "text" });
    items.push(field(rule.label || rule.key, editor, rule.ftype === "list" ? "每行輸入一項。" : "", kind === "textarea"));
    editors.push([rule.key, () => {
      const raw = editor.value.trim();
      if (rule.ftype === "list") return stringList(raw);
      if (rule.ftype === "number" && raw && Number.isFinite(Number(raw))) return Number(raw);
      return raw;
    }]);
  }
  return { items, read: () => Object.fromEntries(editors.map(([key, read]) => [key, read()])) };
}

function applicationForm(record = null) {
  const amending = Boolean(record);
  const initialProgram = record?.program_id || state.programFilter || state.programs[0]?.program_id || "";
  const program = selectControl(state.programs.map((item) => [item.program_id, item.name]), initialProgram);
  program.required = true;
  const ref = input("text");
  const title = input("text", record?.title, { required: true });
  const applicant = input("text", record?.applicant, { required: true });
  const email = input("text", record?.email, { inputMode: "email", autocomplete: "email" });
  const team = input("textarea", (record?.team || []).join("\n"));
  const files = input("file", "", { multiple: true });
  const actor = input("text", "", { required: true });
  const removeFiles = [];
  const options = el("div", "form-grid");
  let dynamic;
  function loadRules(id) {
    dynamic = applicationFieldControls(programFor(id), record?.fields || {}, email);
    options.hidden = !dynamic.items.length;
    options.replaceChildren(...dynamic.items);
  }
  loadRules(initialProgram);
  program.addEventListener("change", () => loadRules(program.value));
  const core = el("div", "form-grid", amending ? null : field("資助計劃", program, "", true),
    amending ? null : field("申請編號（選填）", ref, "留空會自動編配申請編號。", true),
    field("項目名稱", title), field("申請機構／人", applicant), field("聯絡電郵", email),
    field("團隊成員", team, "每行輸入一名成員。", true),
    amending ? field("修訂人", actor) : null);
  let fileList;
  if (amending && record.documents?.length) {
    fileList = el("fieldset", "form-group", el("legend", "", "現有附件"));
    for (const file of record.documents) {
      const toggle = input("checkbox");
      removeFiles.push([file.name, toggle]);
      fileList.append(el("label", "check-choice", toggle, el("span", "", `移除 ${file.name}`)));
    }
  }
  const instructions = amending
    ? el("p", "hint", "修訂後系統會重新核查，原有評分及人工覆核確認會清除。")
    : el("p", "hint", "資料未齊也可登記，收件後可查看待補交項目。");
  return saveForm(amending ? "補件或修訂申請" : "申請資料", [instructions, core, options, fileList,
    field(amending ? "新附件或替換檔案" : "上載附件", files,
      amending ? "上載同名檔案可替換現有附件。" : "檔案可一次選取多份。")], {
    inCase: amending, label: amending ? "儲存修訂" : "登記申請", success: amending ? "已儲存修訂並重新核查。" : "已登記申請。",
    submit: () => {
      const metadata = {
        program_id: amending ? record.program_id : program.value,
        title: title.value.trim(), applicant: applicant.value.trim(), email: email.value.trim(),
        team: stringList(team.value), fields: { ...record?.fields, ...dynamic.read() },
      };
      if (!amending && ref.value.trim()) metadata.app_id = ref.value.trim();
      const body = new FormData();
      body.append("metadata", JSON.stringify(metadata));
      for (const file of files.files) body.append("files", file);
      if (amending) {
        body.append("revision", record.revision);
        body.append("actor", actor.value.trim());
        for (const [name, toggle] of removeFiles) if (toggle.checked) body.append("removed_files", name);
      }
      return api(amending ? `${casePath(record.id)}/materials` : "/api/cases", { method: amending ? "PUT" : "POST", body });
    },
  });
}

function renderNew() {
  if (state.programs.length) show(viewTitle("新增申請"), applicationForm());
  else show(viewTitle("新增申請"), el("p", "muted", "未載入任何資助計劃。請檢查計劃配置。"));
}

function renderMail() {
  const message = input("file", "", { required: true, accept: ".eml,message/rfc822" });
  const form = saveForm("電郵檔案", [field("選擇 .eml 檔案", message, "請從電郵程式儲存原始電郵為 .eml 檔案，匯入時會一併處理附件。")], {
    label: "匯入個案", success: "已匯入電郵個案。",
    submit: () => {
      const body = new FormData();
      body.append("message", message.files[0]);
      return api("/api/mail", { method: "POST", body });
    },
  });
  show(viewTitle("匯入電郵"), form);
}

function repeatFields(title, addLabel, items, build) {
  const parent = el("fieldset", "form-group", el("legend", "", title));
  const entries = [];
  const rows = el("div", "stack");
  const empty = el("p", "hint", "未有記錄，可按下方按鈕新增。");
  function update() {
    empty.hidden = entries.length > 0;
    entries.forEach((entry, index) => {
      entry.legend.textContent = `${title} ${index + 1}`;
      entry.remove.setAttribute("aria-label", `移除${title} ${index + 1}`);
    });
  }
  function add(value, focus = false) {
    const entry = build(value);
    entry.legend = el("strong", "");
    entry.remove = button("移除", () => {
      entries.splice(entries.indexOf(entry), 1);
      entry.row.remove();
      update();
      addButton.focus();
    }, "quiet");
    entry.row = el("div", "form-row", el("div", "form-row-options", entry.legend, entry.remove), el("div", "form-grid", ...entry.fields));
    entries.push(entry);
    rows.append(entry.row);
    update();
    if (focus) entry.row.querySelector("input, select, textarea")?.focus();
  }
  const addButton = button(addLabel, () => add({}, true), "secondary", "plus");
  parent.append(empty, rows, addButton);
  items.forEach((value) => add(value));
  update();
  return { parent, read: () => entries.map((entry) => entry.read()) };
}

function scoresForm(record, program) {
  const criteria = program?.criteria || [];
  const initial = record.scores?.length ? record.scores : [{}];
  const scores = repeatFields("評審", "新增評審", initial, (entry) => {
    const reviewer = input("text", entry.reviewer, { required: true });
    const comment = input("textarea", entry.comment);
    const fields = criteria.map((criterion) => [criterion, input("number", entry.criteria?.[criterion.name], {
      required: true, min: 0, max: criterion.max_score, step: "any",
    })]);
    return {
      fields: [field("評審人", reviewer, "", true),
        ...fields.map(([criterion, control]) => field(`${criterion.name}（滿分 ${criterion.max_score}）`, control)),
        field("評審意見（選填）", comment, "", true)],
      read: () => ({ reviewer: reviewer.value.trim(), comment: comment.value.trim(),
        criteria: Object.fromEntries(fields.map(([criterion, control]) => [criterion.name, control.valueAsNumber])) }),
    };
  });
  if (!criteria.length) return panel("登記評分", el("p", "muted", "未有此計劃的評分準則。請檢查計劃配置。"), button("返回", closeEditor));
  return saveForm("登記評分", [el("p", "hint", "此表單儲存整組評分，包括評審名單及評語。"), scores.parent], {
    inCase: true, label: "儲存評分", success: "已儲存並重新匯總評分。",
    submit: () => jsonRequest(`${casePath(record.id)}/scores`, "PUT", { revision: record.revision, scores: scores.read() }),
  });
}

function resolutionForm(record) {
  const actor = input("text", "", { required: true });
  const reason = input("textarea", "", { required: true });
  return saveForm("登記人工覆核", [field("覆核人", actor), field("覆核結果及理由", reason,
    "記下已覆核的發現、確認結果及理據。")], {
    inCase: true, label: "確認覆核", success: "已登記人工覆核。",
    submit: () => jsonRequest(`${casePath(record.id)}/resolution`, "POST", { revision: record.revision, actor: actor.value.trim(), reason: reason.value.trim() }),
  });
}

function decisionForm(record, program) {
  const assessment = assessmentFor(record);
  const requirement = signoffRequirement(record, program);
  const actor = input("text", "", { required: true });
  const reason = input("textarea", "", { required: true });
  const approved = input("radio", "approved", { name: "outcome", required: true, disabled: !assessment.approval_allowed });
  const declined = input("radio", "declined", { name: "outcome", required: true, disabled: !assessment.decline_allowed });
  const choices = el("fieldset", "form-group", el("legend", "", "批核結果"),
    el("label", "radio-choice", approved, "批核申請"), el("label", "radio-choice", declined, "拒絕申請"),
    !assessment.approval_allowed ? el("p", "hint", "待處理事項完成後才可批核申請。") : null);
  return saveForm("作出批核", [el("p", "hint", requirement.text), choices, field("批核人", actor), field("批核理由", reason),
    el("p", "hint", "確認後會鎖定個案的申請資料及評分，並產生結果通知稿。")], {
    inCase: true, label: "確認批核結果", success: "已登記批核結果。",
    submit: () => jsonRequest(`${casePath(record.id)}/decision`, "POST", {
      revision: record.revision, actor: actor.value.trim(), reason: reason.value.trim(), outcome: approved.checked ? approved.value : declined.value,
    }),
  });
}

function dateField(value = "", required = false) {
  return input("date", value ? value.slice(0, 10) : "", { required });
}

function projectForm(record) {
  const data = record.project || {};
  const actor = input("text", "", { required: true });
  const milestoneEditor = repeatFields("里程碑", "新增里程碑", data.milestones || [], (row) => {
    const name = input("text", row.name, { required: true });
    const due = dateField(row.due, true);
    const status = selectControl([["pending", "待完成"], ["done", "已完成"]], row.status === "done" ? "done" : "pending");
    return {
      fields: [field("里程碑名稱", name, "", true), field("到期日", due), field("進度", status)],
      read: () => ({ name: name.value.trim(), due: due.value, status: status.value }),
    };
  });
  const disbursementEditor = repeatFields("資助發放", "新增發放記錄", data.disbursements || [], (row) => {
    const name = input("text", row.name, { required: true });
    const due = dateField(row.due, true);
    const amount = input("number", row.amount, { required: true, min: 0, step: "0.01" });
    const paid = input("number", row.paid_amount ?? 0, { min: 0, step: "0.01" });
    const paidAt = dateField(row.paid_at);
    return {
      fields: [field("款項名稱", name, "", true), field("發放期限", due), field("計劃發放額（HKD）", amount),
        field("已發放額（HKD）", paid), field("發放日期（選填）", paidAt)],
      read: () => ({ name: name.value.trim(), due: due.value, amount: amount.valueAsNumber, paid_amount: Number(paid.value), paid_at: paidAt.value }),
    };
  });
  const reportEditor = repeatFields("定期報告", "新增報告", data.periodic_reports || [], (row) => {
    const name = input("text", row.name, { required: true });
    const due = dateField(row.due, true);
    const submitted = dateField(row.submitted_at);
    return {
      fields: [field("報告名稱", name, "", true), field("到期日", due), field("提交日期（選填）", submitted)],
      read: () => ({ name: name.value.trim(), due: due.value, submitted_at: submitted.value }),
    };
  });
  return saveForm("更新項目進度", [field("更新人", actor), milestoneEditor.parent, disbursementEditor.parent, reportEditor.parent], {
    inCase: true, label: "儲存項目進度", success: "已儲存項目進度。",
    submit: () => jsonRequest(`${casePath(record.id)}/project`, "PUT", {
      revision: record.revision, actor: actor.value.trim(), milestones: milestoneEditor.read(),
      disbursements: disbursementEditor.read(), periodic_reports: reportEditor.read(),
    }),
  });
}

// ---------- 系統管理頁（計劃成員／賬號／個案可見性／審計鏈） ----------

const adminRenderers = {
  members: renderPlanMembers,
  accounts: renderAccounts,
  grants: renderGrants,
  audit: renderAuditChain,
};

function renderAdmin(page) {
  const target = adminPages.find((item) => item.key === page);
  if (!target || !adminRenderers[page]) {
    location.hash = queueHref("all");
    return;
  }
  if (!target.allowed()) {
    show(viewTitle(target.title), messageBox("此頁面僅限管理員（或審計員）使用；如需權限請聯絡系統管理員。", "error"));
    return;
  }
  adminRenderers[page]();
}

function adminLoading(title, lead, reload) {
  const label = el("p", "loading-label", "正在載入…");
  label.setAttribute("role", "status");
  show(viewTitle(title, lead, button("重新載入", reload, "secondary", "reload")), label);
}

function roleText(role) {
  return roleLabels[role] || role || "—";
}

function planMemberPath(planId) {
  return "/api/plans/" + encodeURIComponent(planId) + "/members";
}

async function renderPlanMembers(focusPlan = false) {
  const route = state.route;
  const title = "計劃成員與授權";
  const lead = "計劃成員制是唯一授權依據：新建賬號須由管理員在此顯式授予計劃角色，否則該賬號看不到任何計劃。";
  adminLoading(title, lead, () => renderPlanMembers());
  try {
    const [plans, accounts] = await Promise.all([api("/api/plans"), api("/api/auth/accounts")]);
    if (state.route !== route) return;
    if (!plans.length) {
      show(viewTitle(title, lead), messageBox("沒有可管理的計劃。", "warning"));
      return;
    }
    const planId = plans.some((plan) => plan.program_id === state.adminPlan)
      ? state.adminPlan : plans[0].program_id;
    state.adminPlan = planId;
    const data = await api(planMemberPath(planId));
    if (state.route !== route) return;
    const members = data.members || [];
    const planSelect = selectControl(
      plans.map((plan) => [plan.program_id, plan.name + "（" + plan.program_id + "）"]), planId, "資助計劃");
    planSelect.addEventListener("change", () => {
      state.adminPlan = planSelect.value;
      renderPlanMembers(true);
    });
    const memberTable = members.length
      ? table([
        ["賬號", ""], ["顯示名", ""], ["計劃角色", ""], ["全局角色", ""], ["狀態", ""],
        ["授予人", ""], ["授予時間", "number"], ["操作", ""],
      ], members.map((member) => [
        el("span", "id-text", member.account_id),
        valueText(member.display_name),
        badge(roleText(member.role), "info"),
        valueText(roleText(member.global_role)),
        member.disabled ? badge("已停用", "error") : badge("啟用", "success"),
        valueText(member.granted_by),
        timeText(member.granted_at),
        button("撤銷", async () => {
          if (!window.confirm("確定撤銷 " + member.account_id + " 在計劃 " + planId + " 的成員資格？撤銷後該賬號即無法存取此計劃。")) return;
          try {
            await api(planMemberPath(planId) + "/" + encodeURIComponent(member.account_id), { method: "DELETE" });
            notice("已撤銷 " + member.account_id + " 的計劃成員資格。", "success");
            renderPlanMembers();
          } catch (error) {
            notice(error.message, "error");
          }
        }, "quiet"),
      ]))
      : el("div", "stack",
        messageBox("此計劃尚未有任何成員。", "warning"),
        el("p", "muted", "成員表為空代表除了管理員與審計員，沒有人能存取此計劃；請在下方授予第一個成員。"));
    show(viewTitle(title, lead, button("重新載入", () => renderPlanMembers(), "secondary", "reload")),
      el("div", "stack",
        panel("選擇計劃", field("資助計劃", planSelect, "切換後重新載入該計劃的成員清單。")),
        panel("成員（" + members.length + "）", memberTable),
        panel("授予／改授計劃角色", memberGrantForm(planId, accounts))));
    if (focusPlan) content.querySelector('[aria-label="資助計劃"]')?.focus();
  } catch (error) {
    if (state.route !== route) return;
    showFailure(title, error, () => renderPlanMembers());
  }
}

function memberGrantForm(planId, accounts) {
  const choices = accounts.filter((account) => !account.disabled)
    .map((account) => [account.id, account.display_name + "（" + account.id + "）"]);
  const accountSelect = selectControl(choices, choices.length ? choices[0][0] : "", "成員賬號");
  const roleSelect = selectControl(planRoleChoices, "operator", "計劃角色");
  const errors = el("div");
  errors.setAttribute("role", "alert");
  const submit = button("授予／改授角色", null, "primary");
  submit.type = "submit";
  const form = el("form", "form-layout",
    choices.length
      ? el("div", "form-grid",
        field("成員賬號", accountSelect, "只列出未停用的賬號；admin／audit 是全局例外，不入成員表。"),
        field("計劃角色", roleSelect, "經辦＝收件與指派評審；評審＝評分；主管＝簽發；財務＝台帳。"))
      : messageBox("沒有可授予的啟用賬號。", "warning"),
    errors,
    el("div", "actions", submit));
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (submit.disabled || !choices.length) return;
    const activeRoute = state.route;
    errors.replaceChildren();
    submit.disabled = true;
    try {
      const result = await jsonRequest(planMemberPath(planId), "POST",
        { account_id: accountSelect.value, role: roleSelect.value });
      if (state.route !== activeRoute) return;
      notice("已授予 " + result.member.account_id + "：" + roleText(result.member.role) + "（" + planId + "）。", "success");
      renderPlanMembers();
    } catch (error) {
      errors.replaceChildren(messageBox(error.message, "error"));
    } finally {
      submit.disabled = false;
    }
  });
  return form;
}

async function renderAccounts() {
  const route = state.route;
  const title = "賬號管理";
  const lead = "停用賬號會即時撤銷其全部會話；不可停用當前登入的管理員賬號。賬號由機構單一登入或部署初始化建立，此處不提供新增。";
  adminLoading(title, lead, () => renderAccounts());
  try {
    const accounts = await api("/api/auth/accounts");
    if (state.route !== route) return;
    const rows = accounts.map((account) => {
      const self = Boolean(state.me) && account.id === state.me.account_id;
      const toggle = button(account.disabled ? "恢復" : "停用", async () => {
        if (!account.disabled && !window.confirm("確定停用賬號 " + account.id + "？其全部會話會即時失效。")) return;
        try {
          await jsonRequest("/api/auth/disable", "POST", { username: account.id, restore: Boolean(account.disabled) });
          notice(account.disabled ? "已恢復賬號 " + account.id + "。" : "已停用賬號 " + account.id + "，其會話已即時撤銷。", "success");
          renderAccounts();
        } catch (error) {
          notice(error.message, "error");
        }
      }, account.disabled ? "secondary" : "quiet");
      if (self) {
        toggle.disabled = true;
        toggle.title = "不可停用當前登入的管理員賬號。";
      }
      return [
        el("span", "id-text", account.id),
        valueText(account.display_name),
        valueText(roleText(account.role)),
        account.disabled ? badge("已停用", "error") : badge("啟用", "success"),
        timeText(account.created_at),
        toggle,
      ];
    });
    show(viewTitle(title, lead, button("重新載入", () => renderAccounts(), "secondary", "reload")),
      panel("賬號（" + accounts.length + "）", rows.length
        ? table([["賬號", ""], ["顯示名", ""], ["全局角色", ""], ["狀態", ""], ["建立時間", "number"], ["操作", ""]], rows)
        : emptyBlock("沒有任何賬號。", null, "users")));
  } catch (error) {
    if (state.route !== route) return;
    showFailure(title, error, () => renderAccounts());
  }
}

async function renderGrants() {
  const route = state.route;
  const title = "個案可見性白名單";
  const lead = "白名單是個案級授權：列入的賬號只會看到被授權的個案，未列入者一律按「找不到」處理（防枚舉）。";
  adminLoading(title, lead, () => renderGrants());
  try {
    const [data, accounts, cases] = await Promise.all([
      api("/api/access/grants"), api("/api/auth/accounts"), api("/api/cases")]);
    if (state.route !== route) return;
    const records = Array.isArray(cases) ? cases : (cases.items || []);
    const status = panel("目前狀態", el("div", "stack",
      pairs([
        ["個案級授權開關", data.enabled ? badge("已啟用", "success") : badge("未啟用", "warning")],
        ["目前模式", data.mode === "whitelist" ? badge("白名單", "info") : badge("指派或未設定", "info")],
      ]),
      data.enabled ? null : messageBox("授權表已儲存但未生效：須以 GRANTFLOW_CASE_SCOPE=1 啟動才會過濾個案。", "warning"),
      el("p", "hint", "此開關只控制白名單這一層；指派閘（未指派者讀不到個案）與盲評投影不受它影響。"),
      data.mode === "whitelist" ? null
        : el("p", "hint", "目前沒有任何白名單條目：個案可見性走指派模式（評審只見已指派且未迴避的個案）。")));
    show(viewTitle(title, lead, button("重新載入", () => renderGrants(), "secondary", "reload")),
      el("div", "stack", status, panel("授權表", grantsEditor(data.grants || {}, records, accounts))));
  } catch (error) {
    if (state.route !== route) return;
    showFailure(title, error, () => renderGrants());
  }
}

function grantsEditor(grants, cases, accounts) {
  const rows = el("div", "stack");
  const caseChoices = cases.map((record) => [record.id, record.app_id + " · " + (record.title || "未命名申請")]);
  const accountList = el("datalist");
  accountList.id = "grant-account-options";
  for (const account of accounts) {
    const option = el("option");
    option.value = account.id;
    accountList.append(option);
  }
  const errors = el("div");
  errors.setAttribute("role", "alert");

  function addRow(account = "", ids = []) {
    const selected = new Set(ids);
    const accountInput = input("text", account, { placeholder: "賬號" });
    accountInput.setAttribute("list", "grant-account-options");
    const chips = el("div", "chip-list");
    const picker = selectControl([["", "加入個案…"], ...caseChoices], "", "加入個案");
    function renderChips() {
      if (!selected.size) {
        chips.replaceChildren(el("span", "hint", "尚未加入任何個案；此賬號將看不到任何個案。"));
        return;
      }
      chips.replaceChildren(...[...selected].map((id) => {
        const record = cases.find((item) => item.id === id);
        const remove = button("移除", () => { selected.delete(id); renderChips(); }, "quiet");
        remove.setAttribute("aria-label", "移除個案 " + (record?.app_id || id));
        return el("span", "chip", el("span", "id-text", record?.app_id || id), remove);
      }));
    }
    picker.addEventListener("change", () => {
      if (!picker.value) return;
      selected.add(picker.value);
      picker.value = "";
      renderChips();
    });
    const removeRow = button("移除此列", () => row.remove(), "quiet", "trash");
    const row = el("div", "grant-row",
      field("賬號", accountInput),
      el("div", "field", el("span", "field-label", "可見個案"), chips, picker),
      removeRow);
    row.readGrants = () => ({ account: accountInput.value.trim(), ids: [...selected] });
    rows.append(row);
    renderChips();
  }

  const entries = Object.entries(grants);
  for (const [account, ids] of entries) addRow(account, ids);
  if (!entries.length) addRow();

  function read() {
    const result = {};
    for (const row of rows.children) {
      const { account, ids } = row.readGrants();
      if (!account && !ids.length) continue;
      if (!account) throw new Error("有一列已選個案但未填賬號，請補上賬號或移除該列。");
      const key = account.toLowerCase();
      result[key] = [...new Set([...(result[key] || []), ...ids])];
    }
    return result;
  }

  const add = button("新增一列", () => addRow(), "secondary", "plus");
  const save = button("儲存授權表", async () => {
    let payload;
    try {
      payload = read();
    } catch (error) {
      errors.replaceChildren(messageBox(error.message, "error"));
      return;
    }
    const warning = Object.keys(payload).length
      ? "儲存會以這份清單整表覆蓋現有授權表，確定繼續？"
      : "目前沒有任何條目：儲存後會建立空白名單，除管理員外所有賬號都看不到任何個案。確定繼續？";
    if (!window.confirm(warning)) return;
    const activeRoute = state.route;
    errors.replaceChildren();
    save.disabled = true;
    try {
      const result = await jsonRequest("/api/access/grants", "PUT", { grants: payload });
      if (state.route !== activeRoute) return;
      notice(result.note || "授權表已儲存。", result.enabled ? "success" : "warning");
      renderGrants();
    } catch (error) {
      errors.replaceChildren(messageBox(error.message, "error"));
    } finally {
      save.disabled = false;
    }
  }, "primary");

  return el("div", "stack", accountList, rows,
    el("div", "actions", add, save), errors,
    el("p", "hint", "授權表以「賬號 → 內部個案 ID」儲存；此處以申請編號挑選，系統會換成對應的內部 ID。空白名單代表未授權任何人（管理員除外）。"));
}

async function renderAuditChain() {
  const route = state.route;
  const title = "審計鏈";
  const lead = "由 seq 1 重算全鏈並核對封存章；每次校驗、封存與導出本身都會記入鏈。";
  adminLoading(title, lead, () => renderAuditChain());
  try {
    const result = await api("/api/audit/verify");
    if (state.route !== route) return;
    const intact = result.first_bad === null;
    const verification = panel("鏈校驗結果", el("div", "stack",
      messageBox(intact ? "審計鏈完好：自 seq 1 起逐格重算一致。"
        : "審計鏈在 seq " + result.first_bad + " 出現異常，請立即調查並保留現場。", intact ? "success" : "error"),
      metricTiles([
        ["事件總數", numberText(result.count), ""],
        ["最後序號", numberText(result.last_seq), ""],
        ["第一個異常位置", intact ? "無" : numberText(result.first_bad), intact ? "" : "warning"],
        ["已核對封存章", result.seals_checked ? numberText(result.seals_checked) : "0（未檢查）", result.seals_checked ? "" : "warning"],
      ]),
      el("p", "hint", "first_bad 為 null 代表完好。seals_checked 為 0 代表未檢查封存章（鏈已斷裂時不再核對），不代表封存章通過；尾端截斷的證明力依賴定期封存。")));
    const seal = panel("封存", el("div", "stack",
      el("p", "block-text", "為目前鏈尾蓋章（seq／hash／前綴事件數）。同一 seq 重複封存不會產生重複章。"),
      roleIs("admin")
        ? el("div", "actions", button("封存當前前綴", async () => {
          if (!window.confirm("確定為目前審計鏈尾端蓋章？")) return;
          try {
            const sealed = await jsonRequest("/api/audit/seal", "POST", {});
            notice("已封存至 seq " + sealed.seq + "（前綴 " + sealed.count + " 格，" + timeText(sealed.sealed_at) + "）。", "success");
            renderAuditChain();
          } catch (error) {
            notice(error.message, "error");
          }
        }, "primary"))
        : messageBox("封存僅限管理員執行；審計員可校驗與導出。", "warning")));
    const afterSeq = input("number", "0", { min: "0", step: "1" });
    const limit = input("number", "1000", { min: "1", max: "10000", step: "1" });
    const exportPanel = panel("導出 JSONL", el("div", "stack",
      el("div", "form-grid",
        field("起始序號（after_seq）", afterSeq, "只導出 seq 大於此值的事件；0 代表由頭開始。"),
        field("筆數上限（limit）", limit, "單次上限 10000；端點會自行夾住。")),
      el("div", "actions", button("導出審計事件", async () => {
        try {
          const count = await downloadAuditExport(Number(afterSeq.value) || 0, Number(limit.value) || 1000);
          notice("已導出 " + count + " 筆審計事件（JSONL）。", "success");
        } catch (error) {
          notice(error.message, "error");
        }
      }, "secondary", "download")),
      el("p", "hint", "每次導出都會在鏈上留下一筆 audit_exported 事件。")));
    show(viewTitle(title, lead, button("重新載入", () => renderAuditChain(), "secondary", "reload")),
      el("div", "stack", verification, seal, exportPanel));
  } catch (error) {
    if (state.route !== route) return;
    showFailure(title, error, () => renderAuditChain());
  }
}

async function downloadAuditExport(afterSeq, limit) {
  const headers = { Accept: "application/x-ndjson" };
  const token = sessionToken();
  if (token) {
    headers.Authorization = "Bearer " + token;
    headers["X-GrantFlow-Token"] = token;
  }
  let response;
  try {
    response = await fetch("/api/audit/export?after_seq=" + encodeURIComponent(afterSeq)
      + "&limit=" + encodeURIComponent(limit), { headers });
  } catch {
    throw new Error("無法連接本機伺服器。請確認程式正在執行後重試。");
  }
  if (!response.ok) {
    const data = await response.json().catch(() => null);
    const detail = data?.detail;
    throw new Error(Array.isArray(detail)
      ? detail.map((item) => item.msg || valueText(item)).join("。")
      : detail || "導出失敗（" + response.status + "）。");
  }
  const text = await response.text();
  const url = URL.createObjectURL(new Blob([text], { type: "application/x-ndjson" }));
  const anchor = el("a");
  anchor.href = url;
  anchor.download = "audit-events-after-" + afterSeq + ".jsonl";
  document.body.append(anchor);
  anchor.click();
  anchor.remove();
  URL.revokeObjectURL(url);
  return text.split("\n").filter(Boolean).length;
}

function navigate(focus = true) {
  const route = readRoute();
  state.route = route;
  state.caseRequest++;
  state.activeCase = null;
  state.tab = "overview";
  state.editor = null;
  if (state.keepNotice) state.keepNotice = false;
  else notices.replaceChildren();
  if (route.view === "list" && route.queue !== state.queue) {
    state.queue = route.queue;
    state.statusFilter = "";
  }
  renderRail();
  renderBreadcrumbs();
  if (focus) window.scrollTo(0, 0);
  if (route.view === "case") {
    loadCase(route.id, focus);
    return;
  }
  if (route.view === "notices") {
    renderNotices();
    if (focus) content.focus();
    return;
  }
  if (route.view === "admin") {
    renderAdmin(route.page);
    if (focus) content.focus();
    return;
  }
  if (route.view === "mail") renderMail();
  else if (!state.listReady) {
    loading(route.view === "new" ? "新增申請" : "申請個案", "正在載入資助計劃和個案…");
    reloadRegistry();
  } else if (route.view === "new") renderNew();
  else renderRegister();
  if (focus) content.focus();
}

for (const node of document.querySelectorAll("[data-icon]")) node.append(icon(node.dataset.icon));
document.querySelector(".skip-link").addEventListener("click", (event) => { event.preventDefault(); content.focus(); });
demoButton.addEventListener("click", importDemo);
window.addEventListener("hashchange", () => navigate());

// ---------- 身份、登出與登入導向（規格 §9；OIDC Cookie 流） ----------

const identityNode = document.querySelector("#identity");

function planRoles() {
  const roles = state.me?.plan_roles;
  return roles && typeof roles === "object" ? roles : {};
}

function planCount() {
  return Object.keys(planRoles()).length;
}

// admin／audit 是全局例外（全部計劃／只讀），不由 plan_roles 表示。
function hasGlobalPlanAccess() {
  return Boolean(state.me) && ["admin", "audit"].includes(state.me.role);
}

function isPlanMemberless() {
  return Boolean(state.me) && !hasGlobalPlanAccess() && planCount() === 0;
}

function isLoginPage() {
  return location.pathname.replace(/\/+$/, "") === "/login";
}

// 部署是否配置了機構單一登入：以 /login 頁面是否帶機構登入連結判斷，不新增端點。
async function oidcConfigured() {
  if (state.oidcKnown !== null) return state.oidcKnown;
  try {
    const response = await fetch("/login", { headers: { Accept: "text/html" } });
    const page = await response.text();
    state.oidcKnown = response.ok && page.includes("/auth/oidc/login");
  } catch {
    state.oidcKnown = false;
  }
  return state.oidcKnown;
}

function readCookie(name) {
  for (const part of document.cookie.split(";")) {
    const [key, ...rest] = part.trim().split("=");
    if (key !== name) continue;
    try {
      return decodeURIComponent(rest.join("="));
    } catch {
      return rest.join("=");
    }
  }
  return "";
}

async function signOut() {
  // CSRF 雙提交：Cookie 會話的寫入請求必須帶 X-CSRF-Token（規格 §4.2、§10）。
  try {
    await api("/auth/logout", {
      method: "POST", headers: { "X-CSRF-Token": readCookie("grantflow_csrf") },
    });
  } catch (error) {
    // 會話已失效或 CSRF 已過期時仍要離開；其他錯誤留在原頁並說明原因。
    if (![401, 403].includes(error.status)) {
      notice(error.message, "error");
      return;
    }
  }
  window.location.assign("/login");
}

function renderIdentity() {
  if (!identityNode) return;
  const me = state.me;
  if (!me) {
    identityNode.replaceChildren();
    return;
  }
  const nodes = [el("span", "status-label",
    `${me.display_name || me.account_id} · ${roleLabels[me.role] || me.role}`)];
  if (hasGlobalPlanAccess()) nodes.push(badge("全部計劃", "info"));
  else if (planCount()) nodes.push(badge(`計劃 ${planCount()}`, "info"));
  nodes.push(button("登出", me.auth_method === "bearer" ? toggleAuth : signOut, "quiet"));
  identityNode.replaceChildren(...nodes);
}

// ---------- Bearer 會話的登入對話框與頂欄控制（隊友線） ----------

function renderAuthControls() {
  const toggle = document.querySelector("#auth-toggle");
  const identity = document.querySelector("#auth-identity");
  if (!toggle || !identity) return;
  // 已登入時登出統一由身份區負責（Bearer 走 toggleAuth、Cookie/Basic 走 signOut），避免頂欄出現兩個登出。
  toggle.hidden = Boolean(state.me);
  toggle.textContent = "登入";
  identity.hidden = true;
}

function showLoginDialog() {
  document.querySelector("#login-backdrop")?.remove();
  const username = el("input");
  username.type = "text";
  username.autocomplete = "username";
  username.placeholder = "賬號";
  const password = el("input");
  password.type = "password";
  password.autocomplete = "current-password";
  password.placeholder = "口令";
  const message = el("p", "message");
  const submit = button("登入", async () => {
    submit.disabled = true;
    message.textContent = "正在登入…";
    try {
      const result = await api("/api/auth/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ username: username.value.trim(), password: password.value }),
      });
      // 異地登入：202 回傳挑戰 token（不是憑證），改彈 OTP 對話框，不建本機會話。
      if (result && result.challenge_token) {
        showChallengeDialog(result.challenge_token, { expiresIn: result.expires_in });
        return;
      }
      setSessionToken(result.token);
      document.querySelector("#login-backdrop")?.remove();
      await loadMe();
      notice(`已登入：${result.display_name}`, "success");
      state.listReady = false;
      navigate(false);
      if (!["list", "new"].includes(state.route.view)) reloadRegistry();
    } catch (error) {
      message.textContent = error.message || "登入失敗。";
      submit.disabled = false;
    }
  }, "primary");
  const cancel = button("取消", () => document.querySelector("#login-backdrop")?.remove());
  const form = el("div", "login-card",
    el("h2", "", "登入工作台"),
    el("div", "stack",
      field("賬號", username), field("口令", password), message,
      el("div", "row", submit, cancel)));
  form.addEventListener("keydown", (event) => {
    if (event.key === "Enter") submit.click();
  });
  const backdrop = el("div", "login-backdrop", form);
  backdrop.id = "login-backdrop";
  document.body.append(backdrop);
  username.focus();
}

async function toggleAuth() {
  if (!state.me) return showLoginDialog();
  const token = sessionToken();
  if (token) {
    try { await api("/api/auth/logout", { method: "POST" }); } catch { /* 服務端可能已過期，本機仍清除 */ }
  }
  setSessionToken("");
  state.me = null;
  renderAuthControls();
  demoButton.hidden = false;
  notice("已登出。Basic 瀏覽器快取可能仍有效，請關閉瀏覽器以完全登出。", "success");
  state.listReady = false;
  navigate(false);
  if (!["list", "new"].includes(state.route.view)) reloadRegistry();
}

// ---------- 異地登入的 OTP 挑戰對話框（本地口令 202 與 OIDC challenge 參數共用） ----------
// challenge_token 不是憑證：只存於本函式的區域變數，絕不寫入 sessionStorage。
function showChallengeDialog(token, { expiresIn = 600 } = {}) {
  document.querySelector("#login-backdrop")?.remove();
  const otp = el("input");
  otp.type = "text";
  otp.inputMode = "numeric";
  otp.autocomplete = "one-time-code";
  otp.placeholder = "六位驗證碼";
  otp.maxLength = 6;
  const message = el("p", "message", `驗證碼已寄至你的電郵，${Math.round(expiresIn / 60)} 分鐘內有效。`);
  const resend = button("重發驗證碼", async () => {
    resend.disabled = true;
    try {
      const result = await api("/api/auth/login/resend", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ challenge_token: token }),
      });
      message.textContent = "驗證碼已重發；請查看電郵。";
      otp.value = "";
      setTimeout(() => { resend.disabled = false; }, 30000);
    } catch (error) {
      message.textContent = error.message || "暫時無法重發，請稍後再試。";
      resend.disabled = false;
    }
  });
  const submit = button("驗證並登入", async () => {
    submit.disabled = true;
    message.textContent = "正在驗證…";
    try {
      const result = await api("/api/auth/login/verify", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ challenge_token: token, otp: otp.value.trim() }),
      });
      setSessionToken(result.token);
      document.querySelector("#login-backdrop")?.remove();
      cleanChallengeParam();
      state.listReady = false;
      await loadMe();
      notice(`已登入：${result.display_name}`, "success");
      navigate(false);
      if (!["list", "new"].includes(state.route.view)) reloadRegistry();
    } catch (error) {
      message.textContent = error.message || "驗證失敗，請重試。";
      submit.disabled = false;
    }
  }, "primary");
  const cancel = button("取消", () => {
    document.querySelector("#login-backdrop")?.remove();
    cleanChallengeParam();
  });
  const form = el("div", "login-card",
    el("h2", "", "異地登入驗證"),
    el("div", "stack",
      field("驗證碼", otp, "如未收到電郵，可重發驗證碼。"), message,
      el("div", "row", submit, resend, cancel)));
  form.addEventListener("keydown", (event) => {
    if (event.key === "Enter") submit.click();
  });
  const backdrop = el("div", "login-backdrop", form);
  backdrop.id = "login-backdrop";
  document.body.append(backdrop);
  otp.focus();
}

function cleanChallengeParam() {
  // 挑戰 token 現在只出現在 URL fragment（#challenge=...），不會進伺服器存取
  // 日誌；前端讀取後立刻從地址欄清掉，也不留瀏覽器歷史。
  try {
    const url = new URL(window.location.href);
    if (!url.hash || !url.hash.startsWith("#challenge=")) return;
    window.history.replaceState({}, "", url.pathname + url.search);
  } catch { /* URL API 不可用時保留原狀 */ }
}

function pendingChallenge() {
  // 從 URL fragment 讀挑戰 token（OIDC 回調導向 /login#challenge=<token>；
  // fragment 不會被瀏覽器送到伺服器，不進反向代理／伺服器存取日誌）。
  try {
    const match = window.location.hash.match(/^#challenge=([^&]+)/);
    return match ? decodeURIComponent(match[1]) : "";
  } catch { return ""; }
}

async function loadMe() {
  // P1-04：取得登入角色以顯隱界面；取得失敗（未登入/舊後端）時保持原有界面，服務端仍為硬閘。
  try {
    state.me = await api("/api/auth/me");
    demoButton.hidden = Boolean(state.me) && !["operator", "admin"].includes(state.me.role);
    if (state.me?.demo_mode) {
      state.keepNotice = true;
      notices.replaceChildren(demoBanner());
    }
  } catch (error) {
    state.me = null;
    // 規格 §9：只有部署真的配置了機構單一登入才把人導向 /login；本機口令模式維持
    // 原狀（直接顯示介面、由服務端硬閘），也避免在 /login 上再次導向自己造成迴圈。
    if (error.status === 401 && !state.redirecting && !isLoginPage() && await oidcConfigured()) {
      state.redirecting = true;
      window.location.assign("/login");
      return;
    }
  }
  renderIdentity();
  renderAuthControls();
}

document.querySelector("#auth-toggle")?.addEventListener("click", toggleAuth);

loadMe().finally(() => {
  // OIDC 異地挑戰：回調導向 /login#challenge=<token>（fragment 不進伺服器日誌），
  // 前端接手 OTP 對話框並即時清掉地址欄殘留。
  const challenge = pendingChallenge();
  if (challenge) {
    showChallengeDialog(challenge);
    return;
  }
  if (state.redirecting) return;
  navigate(false);
  if (!["list", "new"].includes(state.route.view)) reloadRegistry();
});
