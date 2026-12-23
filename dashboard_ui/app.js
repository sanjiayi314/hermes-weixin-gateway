// 哈基米 Console 前端：零构建、零依赖。
// 安全约定：所有动态内容一律 document.createElement + textContent / Text 节点构造，
// 本文件不使用任何会把字符串当作 HTML 或代码解析的 API。
"use strict";

(() => {
  const $ = (sel) => document.querySelector(sel);
  const $$ = (sel) => Array.from(document.querySelectorAll(sel));

  const APP_TITLE = "哈基米 Console";
  const SECTIONS = ["overview", "archive", "models", "docs", "cron", "settings", "logs"];
  const MAX_DOC_BYTES = 262144;
  const GP_MAX_BYTES = 1500;
  const HASH_RE = /^(?:[0-9a-fA-F]{8}|d:[0-9a-fA-F]{16})$/;
  const DOC_NAMES = { soul: "SOUL.md", memory: "MEMORY.md", user: "USER.md" };

  const state = {
    csrf: "",
    authed: false,
    routed: false,
    section: "overview",
    host: "",
    port: 0,
    timers: { overview: 0, logs: 0 },
    search: { params: null, offset: 0, limit: 30, total: 0, terms: [] },
    doc: { key: "soul", mtime: null, original: "", exists: false, loaded: false },
    gp: { gid: "", original: "", exists: false, loaded: false, maxBytes: 1500, enabled: true, available: true, items: [], reqSeq: 0, listSeq: 0, overLimit: false },
    settings: { tab: "trigger", revision: null, groupAdminFull: false },
    log: { source: "gateway" },
    groupsLoaded: false,
  };

  // ------------------------------------------------------------------
  // DOM 辅助（只用 textContent / Text 节点）
  // ------------------------------------------------------------------

  function el(tag, opts = {}, ...children) {
    const node = document.createElement(tag);
    if (opts.className) node.className = opts.className;
    if (opts.text !== undefined && opts.text !== null) node.textContent = String(opts.text);
    if (opts.attrs) {
      for (const [k, v] of Object.entries(opts.attrs)) {
        if (v === null || v === undefined || v === false) continue;
        node.setAttribute(k, v === true ? "" : String(v));
      }
    }
    if (opts.on) {
      for (const [type, fn] of Object.entries(opts.on)) node.addEventListener(type, fn);
    }
    for (const child of children) {
      if (child !== null && child !== undefined) node.append(child);   // 字符串会变成 Text 节点
    }
    return node;
  }

  function badge(text, kind = "") {
    return el("span", { className: kind ? `badge ${kind}` : "badge", text });
  }

  function emptyItem(text) {
    return el("li", { className: "empty", text });
  }

  function emptyRow(colspan, text) {
    return el("tr", { className: "empty-row" }, el("td", { attrs: { colspan }, text }));
  }

  function kvList(dl, pairs) {
    dl.replaceChildren();
    for (const [k, v] of pairs) {
      dl.append(el("dt", { text: k }), el("dd", { text: v === null || v === undefined || v === "" ? "—" : v }));
    }
  }

  function escapeRegExp(s) {
    return s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  }

  // 搜索高亮：split + <mark> 文本节点，绝不拼接 HTML
  function appendHighlighted(parent, text, terms) {
    const list = (terms || []).filter(Boolean);
    if (!list.length) {
      parent.append(text);
      return;
    }
    const re = new RegExp(`(${list.map(escapeRegExp).join("|")})`, "gi");
    text.split(re).forEach((part, i) => {
      if (!part) return;
      if (i % 2 === 1) parent.append(el("mark", { text: part }));
      else parent.append(part);
    });
  }

  function fmtTime(ts) {
    if (ts === null || ts === undefined || ts === "") return "—";
    let d;
    if (typeof ts === "number") d = new Date(ts * 1000);
    else d = new Date(String(ts));
    if (Number.isNaN(d.getTime())) return String(ts);
    return d.toLocaleString("zh-CN", { hour12: false });
  }

  function fmtDuration(s) {
    const n = Math.max(0, Math.floor(Number(s) || 0));
    const d = Math.floor(n / 86400);
    const h = Math.floor((n % 86400) / 3600);
    const m = Math.floor((n % 3600) / 60);
    if (d) return `${d} 天 ${h} 小时`;
    if (h) return `${h} 小时 ${m} 分`;
    if (m) return `${m} 分 ${n % 60} 秒`;
    return `${n} 秒`;
  }

  function fmtBytes(n) {
    const v = Number(n) || 0;
    if (v >= 1048576) return `${(v / 1048576).toFixed(1)} MB`;
    if (v >= 1024) return `${(v / 1024).toFixed(1)} KB`;
    return `${v} B`;
  }

  const liveRaf = { status: 0, alert: 0 };
  function announceLive(msg, region = "status") {
    const key = region === "alert" ? "alert" : "status";
    const node = $(key === "alert" ? "#liveAlert" : "#liveStatus");
    if (!node) return;
    if (liveRaf[key]) {
      cancelAnimationFrame(liveRaf[key]);
      liveRaf[key] = 0;
    }
    node.textContent = "";
    const text = String(msg);
    liveRaf[key] = requestAnimationFrame(() => {
      liveRaf[key] = 0;
      node.textContent = text;
    });
  }

  let toastTimer = 0;
  function toast(msg, kind = "info") {
    const text = String(msg);
    const t = $("#toast");
    t.textContent = text;
    t.className = kind === "error" ? "toast error" : "toast";
    t.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { t.hidden = true; }, kind === "error" || kind === "warn" ? 6000 : 3500);
    announceLive(text, kind === "error" ? "alert" : "status");
  }

  // ------------------------------------------------------------------
  // 共享内联字段错误辅助（WCAG 3.3.1 / 3.3.3 / 4.1.2）
  // ------------------------------------------------------------------

  const fieldErrorBound = new WeakSet();
  const fieldErrorValues = new WeakMap();

  function addDescribedBy(field, id) {
    if (!field || !id) return;
    const tokens = (field.getAttribute("aria-describedby") || "").split(/\s+/).filter(Boolean);
    if (!tokens.includes(id)) {
      tokens.push(id);
      field.setAttribute("aria-describedby", tokens.join(" "));
    }
  }

  function removeDescribedBy(field, id) {
    if (!field || !id) return;
    const tokens = (field.getAttribute("aria-describedby") || "").split(/\s+/).filter(Boolean).filter((t) => t !== id);
    if (tokens.length) field.setAttribute("aria-describedby", tokens.join(" "));
    else field.removeAttribute("aria-describedby");
  }

  function fieldErrorId(field) {
    return field && field.id ? `${field.id}-error` : "";
  }

  function clearFieldErrorOnChange(field) {
    if (!field) return;
    if (fieldErrorValues.has(field) && fieldErrorValues.get(field) === field.value) return;
    clearFieldError(field);
  }

  function bindFieldErrorClear(field) {
    if (!field || fieldErrorBound.has(field)) return;
    fieldErrorBound.add(field);
    field.addEventListener("input", () => clearFieldError(field));
    field.addEventListener("change", () => clearFieldErrorOnChange(field));
  }

  function setFieldError(field, message) {
    if (!field) return null;
    const errId = fieldErrorId(field);
    const text = String(message);
    let errEl = errId ? document.getElementById(errId) : null;
    if (!errEl) {
      errEl = el("p", { className: "field-error", attrs: errId ? { id: errId } : undefined, text });
      field.after(errEl);
    } else {
      errEl.textContent = text;
    }
    const details = field.closest("details");
    if (details && !details.open) details.open = true;
    field.setAttribute("aria-invalid", "true");
    if (errId) addDescribedBy(field, errId);
    fieldErrorValues.set(field, field.value);
    bindFieldErrorClear(field);
    return errEl;
  }

  function clearFieldError(field) {
    if (!field) return;
    fieldErrorValues.delete(field);
    const errId = fieldErrorId(field);
    if (errId) {
      const errEl = document.getElementById(errId);
      if (errEl) errEl.remove();
      removeDescribedBy(field, errId);
    }
    field.setAttribute("aria-invalid", "false");
  }

  function clearFormErrors(form) {
    if (!form) return;
    for (const f of form.querySelectorAll("input, select, textarea")) clearFieldError(f);
    for (const errEl of form.querySelectorAll(".field-error")) errEl.remove();
  }

  function focusField(field) {
    if (!field) return;
    const details = field.closest("details");
    if (details && !details.open) details.open = true;
    field.focus();
    if (document.activeElement !== field && details) {
      requestAnimationFrame(() => {
        field.focus();
        if (document.activeElement !== field) {
          requestAnimationFrame(() => field.focus());
        }
      });
    }
  }

  // ------------------------------------------------------------------
  // API
  // ------------------------------------------------------------------

  class ApiError extends Error {
    constructor(status, message) {
      super(message);
      this.status = status;
    }
  }

  async function api(path, { method = "GET", body, query } = {}) {
    let url = path;
    if (query) {
      const q = new URLSearchParams();
      for (const [k, v] of Object.entries(query)) {
        if (v !== "" && v !== null && v !== undefined) q.set(k, String(v));
      }
      const s = q.toString();
      if (s) url += `?${s}`;
    }
    const headers = { Accept: "application/json" };
    const init = { method, headers, credentials: "same-origin", cache: "no-store" };
    if (method !== "GET") {
      headers["X-CSRF-Token"] = state.csrf;
      if (body !== undefined) {
        headers["Content-Type"] = "application/json";
        init.body = JSON.stringify(body);
      }
    }
    let resp;
    try {
      resp = await fetch(url, init);
    } catch {
      throw new ApiError(0, "网络错误：无法连接面板服务");
    }
    let data = null;
    try { data = await resp.json(); } catch { data = null; }
    if (resp.status === 401 && path !== "/api/login") {
      showLogin("登录已过期，请重新登录");
      throw new ApiError(401, "登录已过期");
    }
    if (!resp.ok || !data || data.ok === false) {
      throw new ApiError(resp.status, (data && data.error) || `请求失败（HTTP ${resp.status}）`);
    }
    return data;
  }

  function reportError(err) {
    if (err && err.status === 401) return;   // 已切回登录页
    toast(err && err.message ? err.message : String(err), "error");
  }

  // ------------------------------------------------------------------
  // 对话框（原生 <dialog closedby="any"> + Safari 兜底）
  // ------------------------------------------------------------------

  function setupDialog(dialog) {
    if (!('closedBy' in HTMLDialogElement.prototype)) {
      dialog.addEventListener('click', (event) => {
        if (event.target !== dialog) return;
        const r = dialog.getBoundingClientRect();
        if (r.top <= event.clientY && event.clientY <= r.top + r.height &&
            r.left <= event.clientX && event.clientX <= r.left + r.width) return;
        dialog.close();
      });
    }
    for (const btn of dialog.querySelectorAll("[data-close]")) {
      btn.addEventListener("click", () => dialog.close());
    }
  }

  function confirmAction(text, okLabel = "确认") {
    const dialog = $("#confirmDialog");
    const ok = $("#confirmOk");
    $("#confirmText").textContent = text;
    ok.textContent = okLabel;
    return new Promise((resolve) => {
      const onOk = () => dialog.close("ok");
      ok.addEventListener("click", onOk);
      dialog.addEventListener("close", () => {
        ok.removeEventListener("click", onOk);
        resolve(dialog.returnValue === "ok");
      }, { once: true });
      dialog.returnValue = "";
      dialog.showModal();
    });
  }

  // ------------------------------------------------------------------
  // 主题（dark-mode-toggle）
  // ------------------------------------------------------------------

  const schemeMeta = document.querySelector('meta[name="color-scheme"]');
  const darkQuery = window.matchMedia("(prefers-color-scheme: dark)");

  function storedScheme() {
    try {
      const v = localStorage.getItem("color-scheme");
      return v === "light" || v === "dark" ? v : "system";
    } catch {
      return "system";
    }
  }

  function syncThemeUI(choice) {
    for (const r of $$('input[name="theme"]')) r.checked = r.value === choice;
    $("#themeSystemLabel").textContent = `跟随系统（当前：${darkQuery.matches ? "深色" : "浅色"}）`;
  }

  function applyScheme(choice) {
    schemeMeta.content = choice === "light" || choice === "dark" ? choice : "light dark";
    syncThemeUI(choice);
  }

  function setupTheme() {
    for (const r of $$('input[name="theme"]')) {
      r.addEventListener("change", () => {
        if (!r.checked) return;
        try {
          if (r.value === "system") localStorage.removeItem("color-scheme");
          else localStorage.setItem("color-scheme", r.value);
        } catch { /* 隐私模式下 localStorage 不可用：只对本页生效 */ }
        applyScheme(r.value);
      });
    }
    window.addEventListener("storage", (event) => {
      if (event.key === "color-scheme" || event.key === null) applyScheme(storedScheme());
    });
    // 系统主题变化只更新标签文字，绝不删除用户已保存的偏好
    darkQuery.addEventListener("change", () => syncThemeUI(storedScheme()));
    applyScheme(storedScheme());
  }

  // ------------------------------------------------------------------
  // 登录 / 登出
  // ------------------------------------------------------------------

  function stopTimers() {
    clearInterval(state.timers.overview);
    clearInterval(state.timers.logs);
    state.timers.overview = 0;
    state.timers.logs = 0;
  }

  function showLogin(message = "") {
    state.authed = false;
    state.routed = false;
    state.csrf = "";
    stopTimers();
    setDrawer(false, { restoreFocus: false });
    $("#app").hidden = true;
    $("#login").hidden = false;
    document.title = `登录 - ${APP_TITLE}`;
    $("#loginError").textContent = message;
    const pw = $("#password");
    pw.value = "";
    pw.setAttribute("aria-invalid", "false");
    pw.focus();
  }

  function showApp() {
    state.authed = true;
    $("#login").hidden = true;
    $("#app").hidden = false;
    $("#hostInfo").textContent = state.host ? `${state.host}:${state.port}` : "";
    syncDrawerViewport();
    route();
  }

  async function checkAuth() {
    try {
      const s = await api("/api/auth/status");
      state.host = s.host || "";
      state.port = s.port || 0;
      if (Array.isArray(s.bot_names) && s.bot_names.length) {
        $("#brandSub").textContent = `${s.bot_names.join(" / ")} · WeChat Agent`;
      }
      if (s.authenticated) {
        state.csrf = s.csrf_token || "";
        showApp();
      } else {
        showLogin();
      }
    } catch (err) {
      showLogin(err.message);
    }
  }

  function setupAuth() {
    const pwInput = $("#password");
    pwInput.addEventListener("input", () => {
      pwInput.setAttribute("aria-invalid", "false");
      $("#loginError").textContent = "";
    });
    $("#loginForm").addEventListener("submit", async (event) => {
      event.preventDefault();
      const pw = $("#password");
      const btn = $("#loginSubmit");
      $("#loginError").textContent = "";
      pw.setAttribute("aria-invalid", "false");
      btn.disabled = true;
      try {
        const res = await api("/api/login", { method: "POST", body: { password: pw.value } });
        state.csrf = res.csrf_token || "";
        pw.value = "";
        pw.setAttribute("aria-invalid", "false");
        await checkAuth();
      } catch (err) {
        $("#loginError").textContent = err.message;
        pw.setAttribute("aria-invalid", "true");
        pw.select();
      } finally {
        btn.disabled = false;
      }
    });
    $("#logoutBtn").addEventListener("click", async () => {
      if (docDirty() && !(await confirmAction("当前文档有未保存的修改，确定要退出吗？", "退出"))) return;
      if (gpDirty() && !(await confirmAction("当前群画像有未保存的修改，确定要退出吗？", "退出"))) return;
      try {
        await api("/api/logout", { method: "POST", body: {} });
      } catch (err) {
        if (err.status !== 401) reportError(err);
      }
      state.doc.loaded = false;
      state.gp.loaded = false;
      state.gp.gid = "";
      state.gp.reqSeq += 1;   // 作废退出前仍在途的加载/保存/删除回包
      state.gp.listSeq += 1;
      state.groupsLoaded = false;
      applyScheme(storedScheme());   // Clear-Site-Data 会清空 localStorage：主题回到跟随系统
      showLogin();
    });
  }

  // ------------------------------------------------------------------
  // 共享选项卡列表辅助函数（WAI-ARIA Tabs Pattern）
  // ------------------------------------------------------------------

  function initTablist(tablistEl, options = {}) {
    if (!tablistEl) return null;
    const tabs = Array.from(tablistEl.querySelectorAll('[role="tab"]'));
    if (!tabs.length) return null;

    const {
      getKey = (tab) => tab.id,
      onBeforeSelect = null,
      onSelect = null,
      hiddenValue = "until-found",
    } = options;

    const tabPanels = tabs.map((tab) => {
      const id = tab.getAttribute("aria-controls");
      return id ? document.getElementById(id) : null;
    });
    const uniquePanels = Array.from(new Set(tabPanels.filter(Boolean)));
    const isSinglePanel = uniquePanels.length === 1;
    const singlePanel = isSinglePanel ? uniquePanels[0] : null;
    let pending = false;

    function getCurrentTab() {
      return tabs.find((t) => t.getAttribute("aria-selected") === "true") || tabs[0];
    }

    function applySelection(activeTab, { focus = false } = {}) {
      for (let i = 0; i < tabs.length; i += 1) {
        const tab = tabs[i];
        const on = tab === activeTab;
        tab.setAttribute("aria-selected", String(on));
        tab.tabIndex = on ? 0 : -1;
        if (on) {
          tab.scrollIntoView({ block: "nearest", inline: "nearest" });
          if (focus) tab.focus();
        }
        if (!isSinglePanel && tabPanels[i]) {
          if (on) tabPanels[i].removeAttribute("hidden");
          else tabPanels[i].setAttribute("hidden", hiddenValue);
        }
      }
      if (isSinglePanel && singlePanel && activeTab.id) {
        singlePanel.setAttribute("aria-labelledby", activeTab.id);
      }
    }

    async function activate(tab, { focus = false, skipBefore = false } = {}) {
      if (!tab || pending) return false;
      const current = getCurrentTab();
      if (!skipBefore && typeof onBeforeSelect === "function") {
        pending = true;
        let allowed = true;
        try {
          allowed = (await onBeforeSelect(tab, current)) !== false;
        } finally {
          pending = false;
        }
        if (!allowed) {
          if (focus && current) current.focus();
          return false;
        }
      }
      applySelection(tab, { focus });
      if (typeof onSelect === "function") {
        await Promise.resolve(onSelect(tab, getKey(tab))).catch(reportError);
      }
      return true;
    }

    tabs.forEach((tab, i) => {
      tab.addEventListener("click", () => {
        activate(tab, { focus: false });
      });
      tab.addEventListener("keydown", (event) => {
        let idx = -1;
        if (event.key === "ArrowRight") idx = (i + 1) % tabs.length;
        else if (event.key === "ArrowLeft") idx = (i + tabs.length - 1) % tabs.length;
        else if (event.key === "Home") idx = 0;
        else if (event.key === "End") idx = tabs.length - 1;
        if (idx === -1) return;
        event.preventDefault();
        activate(tabs[idx], { focus: true });
      });
    });

    if (!isSinglePanel) {
      tabPanels.forEach((panel, i) => {
        if (!panel) return;
        // 浏览器 Ctrl+F 命中隐藏 tab 面板内的设置项时自动切换并展示对应 tab
        panel.addEventListener("beforematch", () => {
          activate(tabs[i], { focus: false, skipBefore: true });
        });
      });
    }

    function selectByKey(key, { focus = false, triggerOnSelect = false } = {}) {
      const target = tabs.find((t) => getKey(t) === key);
      if (!target) return false;
      applySelection(target, { focus });
      if (triggerOnSelect && typeof onSelect === "function") {
        Promise.resolve(onSelect(target, key)).catch(reportError);
      }
      return true;
    }

    return { select: selectByKey, activate };
  }

  // ------------------------------------------------------------------
  // 路由与导航
  // ------------------------------------------------------------------

  const mobileNavQuery = window.matchMedia("(width < 768px)");
  const FOCUSABLE_SEL = 'a[href], button:not(:disabled), input:not(:disabled), select:not(:disabled), textarea:not(:disabled), [tabindex]:not([tabindex="-1"])';
  let pendingNavFocus = false;

  function focusActiveSection(section = state.section) {
    const sec = $(`section[data-section="${section}"]`);
    const target = (sec && sec.querySelector("h1")) || $("#main");
    if (target) target.focus();
  }

  function setDrawer(open, { restoreFocus = false } = {}) {
    const sidebar = $("#sidebar");
    const topbar = $(".topbar");
    const main = $("#main");
    const toggle = $("#navToggle");
    const backdrop = $("#navBackdrop");
    const isMobile = mobileNavQuery.matches;
    const shouldOpen = Boolean(open) && isMobile;

    sidebar.classList.toggle("open", shouldOpen);
    toggle.setAttribute("aria-expanded", String(shouldOpen));
    backdrop.hidden = !shouldOpen;

    if (!isMobile) {
      sidebar.removeAttribute("role");
      sidebar.removeAttribute("aria-modal");
      sidebar.inert = false;
      topbar.inert = false;
      main.inert = false;
      return;
    }

    if (shouldOpen) {
      sidebar.setAttribute("role", "dialog");
      sidebar.setAttribute("aria-modal", "true");
      sidebar.inert = false;
      topbar.inert = true;
      main.inert = true;
      const target = sidebar.querySelector('[aria-current="page"]') || $("#navClose");
      if (target) target.focus();
    } else {
      sidebar.removeAttribute("role");
      sidebar.removeAttribute("aria-modal");
      topbar.inert = false;
      main.inert = false;
      sidebar.inert = true;
      if (restoreFocus) toggle.focus();
    }
  }

  function syncDrawerViewport() {
    setDrawer(false, { restoreFocus: false });
  }

  function route({ focusHeading = false } = {}) {
    if (!state.authed) return;
    const rawHash = location.hash.slice(1);
    if (rawHash === "main" && state.routed) {
      const main = $("#main");
      if (main) main.focus();
      return;
    }
    const drawerWasOpen = $("#sidebar").classList.contains("open");
    const shouldFocusSection = focusHeading || pendingNavFocus || drawerWasOpen;
    pendingNavFocus = false;
    let section = rawHash;
    if (!SECTIONS.includes(section)) section = "overview";
    state.section = section;
    state.routed = true;
    let activeHeading = null;
    for (const sec of $$("section[data-section]")) {
      const active = sec.dataset.section === section;
      sec.hidden = !active;
      if (active) activeHeading = sec.querySelector("h1");
    }
    const headingText = activeHeading ? activeHeading.textContent.trim() : "";
    document.title = headingText ? `${headingText} - ${APP_TITLE}` : APP_TITLE;
    for (const a of $$("[data-nav]")) {
      if (a.dataset.nav === section) a.setAttribute("aria-current", "page");
      else a.removeAttribute("aria-current");
    }
    setDrawer(false, { restoreFocus: false });
    if (shouldFocusSection) {
      if (activeHeading) activeHeading.focus();
      else focusActiveSection(section);
    }
    stopTimers();
    const loaders = {
      overview: enterOverview,
      archive: enterArchive,
      models: loadModels,
      docs: enterDocs,
      cron: enterCron,
      settings: enterSettings,
      logs: enterLogs,
    };
    Promise.resolve(loaders[section]()).catch(reportError);
  }

  function setupNav() {
    window.addEventListener("hashchange", () => route({ focusHeading: true }));
    const skipLink = $(".skip-link");
    if (skipLink) {
      skipLink.addEventListener("click", (event) => {
        event.preventDefault();
        setDrawer(false, { restoreFocus: false });
        const main = $("#main");
        if (main) main.focus();
      });
    }
    mobileNavQuery.addEventListener("change", syncDrawerViewport);
    syncDrawerViewport();
    $("#navToggle").addEventListener("click", () => {
      const isOpen = $("#sidebar").classList.contains("open");
      setDrawer(!isOpen, { restoreFocus: isOpen });
    });
    $("#navClose").addEventListener("click", () => setDrawer(false, { restoreFocus: true }));
    $("#navBackdrop").addEventListener("click", () => setDrawer(false, { restoreFocus: true }));
    for (const a of $$("#sidebar [data-nav]")) {
      a.addEventListener("click", () => {
        const targetHash = a.getAttribute("href");
        if (targetHash === location.hash || (a.dataset.nav === state.section && !location.hash && a.dataset.nav === "overview")) {
          // 已经在当前路由且点击不会触发 hashchange 时，也立即关闭抽屉并将焦点移至可见分区标题
          setDrawer(false, { restoreFocus: false });
          focusActiveSection(a.dataset.nav);
        } else {
          pendingNavFocus = true;
        }
      });
    }
    document.addEventListener("keydown", (event) => {
      const sidebar = $("#sidebar");
      if (!sidebar.classList.contains("open")) return;
      if (document.querySelector("dialog[open]")) return;
      if (event.key === "Escape") {
        event.preventDefault();
        setDrawer(false, { restoreFocus: true });
        return;
      }
      if (event.key === "Tab" && mobileNavQuery.matches) {
        const focusables = Array.from(sidebar.querySelectorAll(FOCUSABLE_SEL));
        if (!focusables.length) return;
        const first = focusables[0];
        const last = focusables[focusables.length - 1];
        if (event.shiftKey) {
          if (document.activeElement === first || !sidebar.contains(document.activeElement)) {
            event.preventDefault();
            last.focus();
          }
        } else if (document.activeElement === last || !sidebar.contains(document.activeElement)) {
          event.preventDefault();
          first.focus();
        }
      }
    });
  }

  function everyWhileVisible(fn, ms) {
    return setInterval(() => {
      if (document.visibilityState === "visible") fn().catch(reportError);
    }, ms);
  }

  // ------------------------------------------------------------------
  // 1. 总览与监控
  // ------------------------------------------------------------------

  function pill(label, value, kind) {
    return el("li", { className: `pill ${kind || ""}`.trim() }, el("span", { className: "pill-label", text: label }), String(value));
  }

  const BACKUP_STALE_S = 48 * 3600;

  // 异地备份：backup.sh 写出 {ok, ts, time, last_ok_ts, error, ...}；无文件 = 未配置
  function backupPill(bs) {
    if (!bs || typeof bs !== "object" || !Object.keys(bs).length) return pill("异地备份", "未配置", "");
    const status = String(bs.status || "").toLowerCase();
    const lastOk = Number(bs.last_ok_ts || 0);
    const ts = Number(bs.ts || 0);
    const when = bs.time ? String(bs.time) : (ts ? fmtTime(ts) : "");
    if (status === "failed" || bs.ok === false) {
      const last = lastOk ? `（上次成功 ${fmtTime(lastOk)}）` : "";
      return pill("异地备份", `失败${last}`, "bad");
    }
    const refTs = lastOk || ts;
    const stale = status === "stale" || (refTs > 0 && Date.now() / 1000 - refTs > BACKUP_STALE_S);
    if (stale) return pill("异地备份", `已过期 · 上次 ${when || fmtTime(refTs)}`, "warn");
    if (bs.ok === true || status === "ok") return pill("异地备份", `正常 · 上次 ${when || "—"}`, "ok");
    return pill("异地备份", "状态未知", "warn");
  }

  // 桥接状态：来自 bridge_heartbeat.json 的扩展字段
  function bridgeStatusPill(hbData) {
    if (!hbData || typeof hbData !== "object") return null;
    const parts = [];
    const status = hbData.status === undefined || hbData.status === null ? "" : String(hbData.status);
    if (status) parts.push(status);
    if (hbData.poll_ms_p95 !== undefined && hbData.poll_ms_p95 !== null) parts.push(`p95 ${hbData.poll_ms_p95}ms`);
    if (hbData.outbox_len !== undefined && hbData.outbox_len !== null) parts.push(`发件箱 ${hbData.outbox_len}`);
    if (hbData.unaligned_count !== undefined && hbData.unaligned_count !== null) parts.push(`未对齐 ${hbData.unaligned_count}`);
    if (hbData.atspi_errors !== undefined && hbData.atspi_errors !== null) parts.push(`AT-SPI 错误 ${hbData.atspi_errors}`);
    if (!parts.length) return null;
    const okStatus = ["ok", "online", "running", "healthy", "connected"].includes(status.toLowerCase());
    const errs = Number(hbData.atspi_errors) || 0;
    const unaligned = Number(hbData.unaligned_count) || 0;
    const kind = !status ? "" : (okStatus ? (errs > 0 || unaligned > 0 ? "warn" : "ok") : "warn");
    return pill("桥接状态", parts.join(" · "), kind);
  }

  function toolChips(names, off = false) {
    const box = el("div", { className: "tool-chips" });
    const list = Array.isArray(names) ? names : [];
    if (!list.length) box.append(el("span", { className: "muted small", text: off ? "无" : "无（已全部禁用）" }));
    for (const n of list) box.append(el("code", { className: off ? "tool-chip off" : "tool-chip", text: String(n) }));
    return box;
  }

  function onOff(on) { return on ? "开" : "关"; }

  function renderTelemetry(tel) {
    const card = $("#telemetryCard");
    const kv = $("#telemetryKv");
    const toolsDl = $("#telemetryTools");
    if (!tel || typeof tel !== "object") {
      card.hidden = true;
      return;
    }
    card.hidden = false;
    $("#telemetryRev").textContent = tel.config_revision === undefined ? "" : `rev #${tel.config_revision}`;
    if (tel.error) {
      kvList(kv, [["状态", `遥测读取失败（${tel.error}）`]]);
      toolsDl.replaceChildren();
      return;
    }
    const caps = tel.backend_capabilities || {};
    const mcp = caps.mcp_status || {};
    let mcpText = "—";
    if (mcp.state) {
      mcpText = `${mcp.state}（${mcp.servers_configured ?? 0} 个服务）`;
      if (mcp.error) mcpText += ` · ${mcp.error}`;
    }
    const gww = tel.gww || {};
    const gwwStats = gww.stats || {};
    const dec = tel.decider || {};
    const decStats = dec.stats || {};
    const img = tel.image_cache || {};
    const gwwText = `${onOff(gww.enable)} · 已合并 ${gwwStats.merged_items ?? 0} 条 / 刷新 ${gwwStats.flushed ?? 0} 次`;
    let decText = `${onOff(dec.enable)}${dec.shadow_mode ? "（影子）" : ""}`;
    decText += ` · 通过 ${decStats.approved ?? 0} / 拒绝 ${decStats.rejected ?? 0} / 疲劳拦截 ${decStats.fatigue_blocked ?? 0}`;
    let imgText = img.enabled ? (img.active ? "已启用" : `未生效（${img.status || "未知"}）`) : "已关闭";
    if (img.active) imgText += ` · ${img.entries ?? 0} 条，命中 ${img.hits ?? 0} / 未命中 ${img.misses ?? 0}`;
    kvList(kv, [
      ["配置修订号", `#${tel.config_revision ?? 0}`],
      ["MCP 状态", mcpText],
      ["去重丢弃事件", tel.dedup_dropped ?? 0],
      ["重启恢复事件", tel.recovered_seen ?? 0],
      ["GWW 聚合", gwwText],
      ["读空气决策器", decText],
      ["图片缓存", imgText],
      ["群画像数量", `${tel.group_profiles_count ?? 0} 个群`],
    ]);

    const tools = tel.effective_tools || {};
    toolsDl.replaceChildren();
    for (const [label, key] of [["私聊管理员", "private_admin"], ["群管理员", "group_admin"], ["普通群友", "group_member"]]) {
      const t = tools[key] || {};
      const enabled = Array.isArray(t.enabled) ? t.enabled : [];
      const disabled = Array.isArray(t.disabled) ? t.disabled : [];
      const cell = el("dd", {}, toolChips(enabled));
      if (disabled.length) cell.append(el("p", { className: "muted small", text: "已禁用：" }), toolChips(disabled, true));
      toolsDl.append(el("dt", { text: `${label}（${enabled.length} 个）` }), cell);
    }
  }

  function renderOverview(ov) {
    const gw = ov.gateway || {};
    const wd = ov.watchdog || {};
    const health = wd.health;
    const hb = ov.bridge_heartbeat || {};
    const cron = ov.cron || {};
    const arch = ov.archive || {};

    const pills = $("#statusPills");
    pills.replaceChildren();
    pills.append(pill("微信桥接", gw.ws_connected ? "已连接" : "未连接", gw.ws_connected ? "ok" : "bad"));
    if (health) {
      const st = String(health.state || "?");
      pills.append(pill("看门狗", st, st === "ok" ? "ok" : (wd.need_scan ? "bad" : "warn")));
    } else {
      pills.append(pill("看门狗", "未找到 health.json", ""));
    }
    if (typeof hb.age_s === "number") {
      const age = hb.age_s;
      pills.append(pill("心跳", `${fmtDuration(age)}前`, age < 90 ? "ok" : (age < 300 ? "warn" : "bad")));
    } else {
      pills.append(pill("心跳", "无数据", ""));
    }
    const bridgePill = bridgeStatusPill(hb.heartbeat);
    if (bridgePill) pills.append(bridgePill);
    pills.append(backupPill(ov.telemetry && ov.telemetry.backup_status));
    if (cron.enabled) {
      pills.append(pill("定时任务", cron.last_error ? "有错误" : `已运行 ${cron.total_jobs || 0} 个`, cron.last_error ? "warn" : "ok"));
    } else {
      pills.append(pill("定时任务", "已关闭", ""));
    }
    if (arch.enabled && arch.stats) {
      pills.append(pill("群归档", `${arch.stats.total_messages} 条 / ${arch.stats.group_count} 群`, "ok"));
    } else {
      pills.append(pill("群归档", arch.status || "已禁用", "warn"));
    }
    pills.append(pill("运行时长", fmtDuration(gw.uptime_s), ""));
    pills.append(pill("WS 鉴权", gw.ws_auth_enabled ? "开" : "关", gw.ws_auth_enabled ? "ok" : "warn"));

    // 扫码卡片：看门狗判定掉线且二维码存在时自动出现
    const qrCard = $("#qrCard");
    if (wd.need_scan && wd.qr_available) {
      const src = `/api/qr.png?t=${Date.now()}`;
      $("#qrThumb").src = src;
      $("#qrLarge").src = src;
      $("#qrDetail").textContent = health && health.detail ? String(health.detail) : "";
      qrCard.hidden = false;
    } else {
      qrCard.hidden = true;
    }

    const running = $("#runningList");
    running.replaceChildren();
    const active = Array.isArray(gw.active_sessions) ? gw.active_sessions : [];
    if (!active.length) running.append(emptyItem("没有正在运行的轮次"));
    for (const sid of active) {
      running.append(el("li", {},
        el("span", { className: "grow mono small", text: sid }),
        el("button", { className: "btn danger small", text: "停止", attrs: { type: "button" }, on: { click: () => stopSession(sid) } }),
      ));
    }

    const groups = $("#groupList");
    groups.replaceChildren();
    for (const g of gw.connected_groups || []) {
      groups.append(el("li", {}, el("span", { className: "grow", text: g.group_name }),
        el("span", { className: "muted small num", text: `缓存 ${g.cached_messages} 条` })));
    }
    for (const p of gw.connected_privates || []) {
      groups.append(el("li", {}, el("span", { className: "grow", text: p.name }), badge("私聊")));
    }
    if (!groups.children.length) groups.append(emptyItem("暂未发现群聊或私聊"));

    const avatars = $("#avatarList");
    avatars.replaceChildren();
    const hashes = Object.entries(ov.observed_avatar_hashes || {});
    if (!hashes.length) avatars.append(emptyItem("暂无观测"));
    for (const [nick, h] of hashes) {
      avatars.append(el("li", {}, el("span", { className: "grow", text: nick }), el("code", { text: h })));
    }

    const compat = $("#compatList");
    compat.replaceChildren();
    const entries = Object.entries(ov.compat || {});
    if (!entries.length) compat.append(emptyItem("hermes_compat 不可用"));
    for (const [name, st] of entries) {
      const good = ["ok", "applied", "already_supported"].includes(st);
      const bad = /^(mismatch|error)/.test(st);
      compat.append(el("li", {}, el("span", { className: "grow mono small", text: name }), badge(st, good ? "ok" : (bad ? "bad" : ""))));
    }

    renderTelemetry(ov.telemetry);

    $("#ovUpdated").textContent = `更新于 ${new Date().toLocaleTimeString("zh-CN", { hour12: false })}`;
  }

  function renderSessions(items) {
    const body = $("#sessionsBody");
    body.replaceChildren();
    if (!items.length) {
      body.append(emptyRow(6, "暂无短期会话"));
      return;
    }
    for (const it of items) {
      const actions = el("td", { className: "cell-actions" });
      if (it.running) {
        actions.append(el("button", { className: "btn danger small", text: "停止", attrs: { type: "button" },
          on: { click: () => stopSession(it.session_id) } }));
      }
      actions.append(el("button", { className: "btn small", text: "清空", attrs: { type: "button", disabled: it.message_count === 0 },
        on: { click: () => resetSession(it) } }));
      body.append(el("tr", {},
        el("th", { attrs: { scope: "row", title: it.session_id }, text: it.label }),
        el("td", { text: it.chat_type === "group" ? "群聊" : (it.chat_type === "private" ? "私聊" : it.chat_type) }),
        el("td", { text: it.message_count }),
        el("td", {}, it.running ? badge("运行中", "ok") : badge("空闲")),
        el("td", { className: "cell-text", text: it.last_preview || "—" }),
        actions,
      ));
    }
  }

  async function loadOverview() {
    const [ov, sessions] = await Promise.all([api("/api/overview"), api("/api/sessions")]);
    renderOverview(ov);
    renderSessions(sessions.items || []);
    return ov;
  }

  async function enterOverview() {
    await loadOverview();
    // await 期间用户可能已切到别的栏目：只在仍停留在总览时启动轮询
    if (state.section === "overview" && state.authed && !state.timers.overview) {
      state.timers.overview = everyWhileVisible(loadOverview, 10000);
    }
  }

  async function stopSession(sid) {
    try {
      const res = await api("/api/sessions/stop", { method: "POST", body: { session_id: sid } });
      toast(res.stopped ? "已发送中断信号" : "该会话当前没有运行中的任务");
      await loadOverview();
    } catch (err) {
      reportError(err);
    }
  }

  async function resetSession(item) {
    if (!(await confirmAction(`清空「${item.label}」的短期对话？长期记忆 MEMORY.md / USER.md 不受影响。`, "清空"))) return;
    try {
      await api("/api/sessions/reset", { method: "POST", body: { session_id: item.session_id } });
      toast("已清空短期上下文");
      await loadOverview();
    } catch (err) {
      reportError(err);
    }
  }

  function setupOverview() {
    $("#ovRefresh").addEventListener("click", () => loadOverview().catch(reportError));
    $("#qrOpen").addEventListener("click", () => $("#qrDialog").showModal());
  }

  // ------------------------------------------------------------------
  // 2. 群聊记录搜索
  // ------------------------------------------------------------------

  async function loadGroups() {
    const res = await api("/api/archive/groups");
    const sel = $("#sGroup");
    const current = sel.value;
    sel.replaceChildren(el("option", { attrs: { value: "" }, text: "全部群聊" }));
    for (const g of res.items || []) {
      const note = g.connected ? "" : " · 未连接";
      sel.append(el("option", { attrs: { value: g.group_id }, text: `${g.group_name}（${g.message_count} 条）${note}` }));
    }
    sel.value = current;
    state.groupsLoaded = true;
  }

  async function enterArchive() {
    if (!state.groupsLoaded) await loadGroups();
  }

  function messageTags(m) {
    if (m.is_bot) return el("span", { className: "tag", text: "机器人" });
    if (m.is_admin) return el("span", { className: "tag", text: "管理员" });
    return null;
  }

  function renderSearch(res) {
    const body = $("#archiveBody");
    body.replaceChildren();
    const items = res.items || [];
    if (!items.length) body.append(emptyRow(5, "没有找到匹配的消息"));
    for (const m of items) {
      const content = el("td", { className: "cell-text" });
      appendHighlighted(content, m.text || (m.has_image ? "[图片]" : ""), state.search.terms);
      if (m.has_image && m.text && m.text !== "[图片]") content.append(el("span", { className: "tag", text: "附图" }));
      body.append(el("tr", {},
        el("th", { attrs: { scope: "row" }, text: fmtTime(m.ts) }),
        el("td", { text: m.group_name }),
        el("td", {}, m.sender_name, messageTags(m)),
        content,
        el("td", { className: "cell-actions" }, el("button", {
          className: "btn small", text: "查看上下文", attrs: { type: "button" },
          on: { click: () => openContext(m).catch(reportError) },
        })),
      ));
    }
    const s = state.search;
    s.total = res.total || 0;
    const from = items.length ? s.offset + 1 : 0;
    const to = s.offset + items.length;
    $("#sSummary").textContent = `共 ${s.total} 条`;
    $("#sPage").textContent = items.length ? `第 ${from}–${to} 条` : "";
    $("#sPrev").disabled = s.offset <= 0;
    $("#sNext").disabled = !res.truncated;
  }

  async function runSearch() {
    const s = state.search;
    if (!s.params) return;
    const res = await api("/api/archive/search", { query: { ...s.params, limit: s.limit, offset: s.offset } });
    renderSearch(res);
  }

  async function openContext(m) {
    const res = await api("/api/archive/context", { query: { group_id: m.group_id, message_id: m.id, before: 8, after: 8 } });
    const list = $("#contextList");
    list.replaceChildren();
    $("#contextMeta").textContent = `${m.group_name} · 命中消息 #${m.id} 前后各 8 条`;
    let hitNode = null;
    for (const row of res.items || []) {
      const hit = row.id === m.id;
      const body = el("p", { className: "context-body" });
      appendHighlighted(body, row.text || (row.has_image ? "[图片]" : ""), hit ? state.search.terms : []);
      const li = el("li", { className: hit ? "hit" : "", attrs: { "aria-current": hit ? "true" : null } },
        el("div", { className: "context-head" }, el("strong", { text: row.sender_name }), messageTags(row),
          el("time", { text: fmtTime(row.ts) })),
        body,
      );
      if (hit) hitNode = li;
      list.append(li);
    }
    if (!list.children.length) list.append(emptyItem("这条消息已不在归档中"));
    const dialog = $("#contextDialog");
    dialog.showModal();
    if (hitNode) hitNode.scrollIntoView({ block: "center" });
  }

  function setupArchive() {
    $("#searchForm").addEventListener("submit", (event) => {
      event.preventDefault();
      const query = $("#sQuery").value.trim();
      state.search.params = {
        group_id: $("#sGroup").value,
        query,
        sender: $("#sSender").value.trim(),
        days: $("#sDays").value,
        since: $("#sSince").value,
        until: $("#sUntil").value,
      };
      state.search.terms = query.split(/\s+/).filter(Boolean);
      state.search.offset = 0;
      runSearch().catch(reportError);
    });
    $("#searchForm").addEventListener("reset", () => {
      state.search.params = null;
      state.search.terms = [];
      $("#archiveBody").replaceChildren();
      $("#sSummary").textContent = "";
      $("#sPage").textContent = "";
      $("#sPrev").disabled = true;
      $("#sNext").disabled = true;
    });
    $("#sPrev").addEventListener("click", () => {
      state.search.offset = Math.max(0, state.search.offset - state.search.limit);
      runSearch().catch(reportError);
    });
    $("#sNext").addEventListener("click", () => {
      state.search.offset += state.search.limit;
      runSearch().catch(reportError);
    });
  }

  // ------------------------------------------------------------------
  // 3. 模型与预设
  // ------------------------------------------------------------------

  function modelOptionValue(entry) {
    const alias = /\(alias: ([^)/]+?)(?: \/[^)]*)?\)/.exec(entry);
    if (alias) return alias[1].trim();
    return entry.replace(/^fallback:\s*/, "").replace(/^vertex:\s*/, "").trim();
  }

  function renderModel(m) {
    kvList($("#modelInfo"), [
      ["提供方", m.provider],
      ["模型", m.model],
      ["区域", m.region],
      ["思考强度", m.reasoning_effort],
    ]);
    const dl = $("#modelOptions");
    dl.replaceChildren();
    for (const entry of m.available_models || []) {
      dl.append(el("option", { attrs: { value: modelOptionValue(entry) }, text: entry }));
    }
    const presets = $("#presetList");
    presets.replaceChildren();
    if (!(m.presets || []).length) presets.append(el("p", { className: "empty", text: "暂无预设" }));
    for (const name of m.presets || []) {
      presets.append(el("button", { className: "btn", text: name, attrs: { type: "button" }, on: { click: () => applyPreset(name) } }));
    }
    const fbs = $("#fallbackList");
    fbs.replaceChildren();
    if (!(m.fallback_providers || []).length) fbs.append(emptyItem("未配置备用模型"));
    for (const fb of m.fallback_providers || []) {
      const extra = [fb.region, fb.base_url_host].filter(Boolean).join(" · ");
      fbs.append(el("li", {}, `${fb.provider} / ${fb.model}`, extra ? el("span", { className: "tag", text: extra }) : null));
    }
    const rt = m.last_runtime || {};
    $("#lastRoute").textContent = rt.route || "尚未调用";
  }

  async function loadModels() {
    const ov = await api("/api/overview");
    if (ov.model && !ov.model.error) renderModel(ov.model);
  }

  async function applyPreset(name) {
    if (!(await confirmAction(`应用预设「${name}」？会覆盖 config.yaml 中的模型、区域与备用模型链。`, "应用"))) return;
    try {
      const res = await api("/api/preset", { method: "POST", body: { name } });
      renderModel(res.model);
      toast(`已应用预设 ${res.preset.name}：${res.preset.provider} / ${res.preset.model}`);
    } catch (err) {
      reportError(err);
    }
  }

  function setupModels() {
    const form = $("#modelForm");
    setupFormValidation(form);
    $("#mEffort").addEventListener("change", () => {
      if ($("#mEffort").value) clearFieldError($("#mModel"));
    });
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      clearFormErrors(form);
      const mModel = $("#mModel");
      const model = mModel.value.trim();
      const effort = $("#mEffort").value;
      if (!model && !effort) {
        setFieldError(mModel, "请填写目标模型名（如 hydrogen 或 google/gemini-2.5-pro），或在下方选择一个思考强度。");
        mModel.focus();
        return;
      }
      const body = {};
      if (model) body.model = model;
      if (effort) body.reasoning_effort = effort;
      try {
        const res = await api("/api/model", { method: "POST", body });
        renderModel(res.model);
        mModel.value = "";
        $("#mEffort").value = "";
        toast(`已切换为 ${res.model.provider} / ${res.model.model} [${res.model.reasoning_effort}]`);
      } catch (err) {
        reportError(err);
      }
    });
  }

  // ------------------------------------------------------------------
  // 4. 记忆与人设
  // ------------------------------------------------------------------

  const encoder = new TextEncoder();

  function docDirty() {
    return state.doc.loaded && $("#docEditor").value !== state.doc.original;
  }

  function updateDocMeta() {
    const value = $("#docEditor").value;
    const bytes = encoder.encode(value).length;
    const counter = $("#docCounter");
    counter.textContent = `${value.length} 字符 · ${bytes} / ${MAX_DOC_BYTES} 字节`;
    const over = bytes > MAX_DOC_BYTES;
    counter.classList.toggle("form-error", over);
    const status = $("#docStatus");
    if (!state.doc.loaded) {
      status.textContent = "加载中";
      status.className = "badge";
    } else if (docDirty()) {
      status.textContent = "有未保存的修改";
      status.className = "badge warn";
    } else if (!state.doc.exists) {
      status.textContent = "文件尚不存在（保存后创建）";
      status.className = "badge";
    } else {
      status.textContent = `已保存 · ${fmtTime(state.doc.mtime)}`;
      status.className = "badge ok";
    }
    $("#docSave").disabled = over || !state.doc.loaded || !docDirty();
  }

  let docTablist = null;

  function selectDocTab(key) {
    if (docTablist) docTablist.select(key);
  }

  async function loadDoc(key) {
    state.doc.loaded = false;
    state.doc.key = key;
    selectDocTab(key);
    updateDocMeta();
    const res = await api(`/api/docs/${encodeURIComponent(key)}`);
    $("#docEditor").value = res.content || "";
    state.doc = { key, mtime: res.mtime, original: res.content || "", exists: !!res.exists, loaded: true };
    updateDocMeta();
  }

  async function enterDocs() {
    const tasks = [enterGroupProfiles()];
    if (!state.doc.loaded) tasks.push(loadDoc(state.doc.key));
    await Promise.all(tasks);
  }

  async function saveDoc() {
    const key = state.doc.key;
    const content = $("#docEditor").value;
    try {
      const res = await api(`/api/docs/${encodeURIComponent(key)}`, {
        method: "PUT", body: { content, base_mtime: state.doc.mtime },
      });
      state.doc = { key, mtime: res.mtime, original: content, exists: true, loaded: true };
      updateDocMeta();
      toast(res.backup ? `已保存 ${res.filename}，旧版本已备份为 ${res.filename}.bak` : `已创建 ${res.filename}`);
    } catch (err) {
      reportError(err);
    }
  }

  function setupDocs() {
    const editor = $("#docEditor");
    editor.addEventListener("input", updateDocMeta);
    docTablist = initTablist($("#docTabs"), {
      getKey: (tab) => tab.dataset.doc,
      onBeforeSelect: async (tab) => {
        if (tab.dataset.doc === state.doc.key && state.doc.loaded) return false;
        if (docDirty() && !(await confirmAction(`${DOC_NAMES[state.doc.key]} 有未保存的修改，切换后将丢弃。继续？`, "丢弃并切换"))) {
          return false;
        }
        return true;
      },
      onSelect: (_tab, key) => loadDoc(key),
    });
    $("#docSave").addEventListener("click", saveDoc);
    $("#docReload").addEventListener("click", async () => {
      if (docDirty() && !(await confirmAction("重新加载会丢弃未保存的修改，继续？", "重新加载"))) return;
      loadDoc(state.doc.key).catch(reportError);
    });
    editor.addEventListener("keydown", (event) => {
      if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "s") {
        event.preventDefault();
        if (!$("#docSave").disabled) saveDoc();
      }
    });
    window.addEventListener("beforeunload", (event) => {
      if (docDirty() || gpDirty()) event.preventDefault();
    });
  }

  // ------------------------------------------------------------------
  // 4b. 群聊只读画像（Group Profiles）
  // ------------------------------------------------------------------

  const GP_REDACT_LABELS = { phone: "手机号", email: "邮箱", api_key: "密钥", id_card: "证件号", tags: "XML 标签" };

  function gpDirty() {
    return state.gp.loaded && $("#gpEditor").value !== state.gp.original;
  }

  function updateGpMeta() {
    const g = state.gp;
    const editor = $("#gpEditor");
    const bytes = encoder.encode(editor.value).length;
    const over = bytes > g.maxBytes;
    const counter = $("#gpCounter");
    counter.textContent = over
      ? `${bytes} / ${g.maxBytes} 字节（已超上限，保存时将截断）`
      : `${bytes} / ${g.maxBytes} 字节`;
    counter.classList.toggle("gp-meta-over", over);
    if (over && !g.overLimit) {
      announceLive(`群画像内容已超出 ${g.maxBytes} 字节上限（当前 ${bytes} 字节），保存时将自动截断`, "status");
    }
    g.overLimit = over;
    const status = $("#gpStatus");
    if (!g.available) {
      status.textContent = "画像存储不可用";
      status.className = "badge bad";
    } else if (!g.gid) {
      status.textContent = "请选择群聊";
      status.className = "badge";
    } else if (!g.loaded) {
      status.textContent = "加载中";
      status.className = "badge";
    } else if (gpDirty()) {
      status.textContent = "有未保存的修改";
      status.className = "badge warn";
    } else if (!g.exists) {
      status.textContent = "尚无画像（保存后创建）";
      status.className = "badge";
    } else {
      status.textContent = "已保存";
      status.className = "badge ok";
    }
    const usable = g.available && !!g.gid && g.loaded;
    editor.disabled = !usable;
    $("#gpReload").disabled = !g.available;
    $("#gpDelete").disabled = !usable || !g.exists;
    const gs = $("#gpState");
    if (!g.available) {
      gs.textContent = "不可用";
      gs.className = "badge bad";
    } else if (!g.enabled) {
      gs.textContent = "注入已关闭（可在系统设置开启）";
      gs.className = "badge warn";
    } else {
      gs.textContent = `注入已开启 · ${g.items.filter((it) => it.exists).length} 个群有画像`;
      gs.className = "badge ok";
    }
  }

  function gpOptionLabel(it) {
    return `${it.group_name}（${it.exists ? `${it.bytes} 字节` : "无画像"}）`;
  }

  // 群号可能超过 2^53-1：JS Number 会丢精度，一律用后端给的 group_id_str（缺失时才退回 group_id）
  function gpId(it) {
    return String((it && (it.group_id_str || it.group_id)) || "");
  }

  async function loadGpList(preferGid) {
    const g = state.gp;
    const listSeq = (g.listSeq += 1);
    const res = await api("/api/group-profiles");
    if (listSeq !== g.listSeq) return String(g.gid || "");   // 已有更新的列表请求，丢弃这份过期回包
    g.items = res.items || [];
    g.enabled = res.enabled !== false;
    g.available = res.available !== false;
    g.maxBytes = Number(res.max_bytes) || GP_MAX_BYTES;
    const sel = $("#gpSelect");
    // 以当前选中的群为准：保存/删除/加载期间用户切群后，不能被过期的 preferGid 把选择框拽回去
    const wanted = String(g.gid || preferGid || sel.value || "");
    sel.replaceChildren();
    if (!g.items.length) {
      sel.append(el("option", { attrs: { value: "" }, text: "暂无可选群聊" }));
    }
    for (const it of g.items) {
      sel.append(el("option", { attrs: { value: gpId(it) }, text: gpOptionLabel(it) }));
    }
    const ids = g.items.map((it) => gpId(it));
    let pick = ids.includes(wanted) ? wanted : "";
    if (!pick) {
      const firstWithProfile = g.items.find((it) => it.exists);
      pick = firstWithProfile ? gpId(firstWithProfile) : (ids[0] || "");
    }
    sel.value = pick;
    sel.disabled = !g.items.length;
    return pick;
  }

  async function loadGp(gid) {
    const g = state.gp;
    const seq = (g.reqSeq += 1);
    g.gid = String(gid || "");
    g.loaded = false;
    g.overLimit = false;
    updateGpMeta();
    if (!g.gid || !g.available) {
      $("#gpEditor").value = "";
      updateGpMeta();
      return;
    }
    const res = await api(`/api/group-profiles/${encodeURIComponent(g.gid)}`);
    if (seq !== g.reqSeq || g.gid !== String(gid || "")) return;   // 过期回包 / 加载期间用户已切到别的群：不覆盖编辑器
    $("#gpEditor").value = res.content || "";
    g.original = res.content || "";
    g.exists = !!res.exists;
    g.maxBytes = Number(res.max_bytes) || g.maxBytes;
    g.loaded = true;
    updateGpMeta();
  }

  async function enterGroupProfiles() {
    if (gpDirty()) return;   // 保留未保存的编辑
    const pick = await loadGpList(state.gp.gid);
    if (pick && (!state.gp.loaded || pick !== state.gp.gid)) await loadGp(pick);
    else updateGpMeta();
  }

  async function saveGp() {
    const g = state.gp;
    if (!g.gid || !g.loaded) return;
    const gid = g.gid;
    const content = $("#gpEditor").value;
    const seq = (g.reqSeq += 1);
    const btn = $("#gpSave");
    btn.disabled = true;
    try {
      const res = await api(`/api/group-profiles/${encodeURIComponent(gid)}`, { method: "PUT", body: { content } });
      if (seq === g.reqSeq && g.gid === gid) {   // 保存期间用户若切了群，不把旧群内容回填到新群的编辑器
        $("#gpEditor").value = res.content || "";   // 回填后端清洗脱敏后的最终内容
        g.original = res.content || "";
        g.exists = true;
        g.loaded = true;
      }
      await loadGpList(gid);
      updateGpMeta();
      const notes = [];
      const red = res.redacted && typeof res.redacted === "object" ? res.redacted : {};
      const parts = Object.entries(red)
        .filter(([, n]) => Number(n) > 0)
        .map(([k, n]) => `${GP_REDACT_LABELS[k] || k} ${n} 处`);
      if (parts.length) notes.push(`已自动脱敏/清理：${parts.join("、")}`);
      if (res.truncated) notes.push(`内容超过 ${res.max_bytes} 字节，已截断为 ${res.bytes} 字节`);
      if (notes.length) toast(`画像已保存。${notes.join("；")}。编辑器已回填最终内容。`, "warn");
      else toast(`画像已保存（${res.bytes} / ${res.max_bytes} 字节）`);
    } catch (err) {
      reportError(err);
    } finally {
      btn.disabled = false;
    }
  }

  async function deleteGp() {
    const g = state.gp;
    if (!g.gid || !g.exists) return;
    const gid = g.gid;
    const name = (g.items.find((it) => gpId(it) === gid) || {}).group_name || gid;
    if (!(await confirmAction(`删除「${name}」的群聊画像？此操作不可撤销。`, "删除"))) return;
    const seq = (g.reqSeq += 1);
    try {
      const res = await api(`/api/group-profiles/${encodeURIComponent(gid)}`, { method: "DELETE" });
      if (seq === g.reqSeq && g.gid === gid) {
        $("#gpEditor").value = "";
        g.original = "";
        g.exists = false;
      }
      await loadGpList(gid);
      updateGpMeta();
      toast(res.deleted ? "已删除群聊画像" : "该群本来就没有画像");
    } catch (err) {
      reportError(err);
    }
  }

  function setupGroupProfiles() {
    const sel = $("#gpSelect");
    const editor = $("#gpEditor");
    setupFormValidation($("#gpForm"));
    editor.addEventListener("input", updateGpMeta);
    sel.addEventListener("change", async () => {
      const next = sel.value;
      if (gpDirty() && !(await confirmAction("当前群画像有未保存的修改，切换后将丢弃。继续？", "丢弃并切换"))) {
        sel.value = state.gp.gid;
        return;
      }
      loadGp(next).catch(reportError);
    });
    $("#gpForm").addEventListener("submit", (event) => {
      event.preventDefault();
      saveGp();
    });
    $("#gpReload").addEventListener("click", async () => {
      if (gpDirty() && !(await confirmAction("重新加载会丢弃未保存的修改，继续？", "重新加载"))) return;
      try {
        await loadGpList(state.gp.gid);
        await loadGp($("#gpSelect").value);
      } catch (err) {
        reportError(err);
      }
    });
    $("#gpDelete").addEventListener("click", deleteGp);
    editor.addEventListener("keydown", (event) => {
      if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "s") {
        event.preventDefault();
        $("#gpForm").requestSubmit();
      }
    });
  }

  // ------------------------------------------------------------------
  // 5. 定时任务与设置
  // ------------------------------------------------------------------

  function renderCron(res) {
    const st = res.status || {};
    kvList($("#cronStatus"), [
      ["进程内 ticker", st.enabled ? `开（每 ${st.interval_s}s）` : "关"],
      ["wechat 平台注册", st.platform_registered ? "是" : "否"],
      ["上次 tick", fmtTime(st.last_tick_at)],
      ["上次 / 累计任务", `${st.last_jobs || 0} / ${st.total_jobs || 0}`],
      ["最近错误", st.last_error || "无"],
    ]);
    $("#cronNote").textContent = res.available
      ? ""
      : (res.source === "file" ? "本机未加载 Hermes cron 模块：任务列表只读，暂停/删除不可用。" : "本机未安装 Hermes cron 模块，没有可显示的任务。");
    const body = $("#cronBody");
    body.replaceChildren();
    const jobs = res.jobs || [];
    if (!jobs.length) body.append(emptyRow(6, "暂无定时任务（在管理员私聊里让哈基米创建即可）"));
    for (const job of jobs) {
      const last = el("td", { className: "cell-text" }, job.last_status || "—");
      if (job.last_error) last.append(el("span", { className: "tag", text: job.last_error }));
      body.append(el("tr", {},
        el("th", { attrs: { scope: "row", title: job.prompt_preview || null }, text: job.name || job.id }),
        el("td", { text: job.schedule || "—" }),
        el("td", {}, job.paused ? badge("已暂停", "warn") : badge(job.state || "scheduled", "ok")),
        el("td", { text: fmtTime(job.next_run_at) }),
        last,
        el("td", { className: "cell-actions" },
          el("button", { className: "btn small", text: job.paused ? "恢复" : "暂停",
            attrs: { type: "button", disabled: !res.available }, on: { click: () => toggleJob(job) } }),
          el("button", { className: "btn danger small", text: "删除",
            attrs: { type: "button", disabled: !res.available }, on: { click: () => deleteJob(job) } }),
        ),
      ));
    }
  }

  async function loadCron() {
    renderCron(await api("/api/cron"));
  }

  async function toggleJob(job) {
    try {
      const res = await api(`/api/cron/${encodeURIComponent(job.id)}/toggle`, { method: "POST", body: {} });
      toast(res.job.paused ? `已暂停 ${job.name || job.id}` : `已恢复 ${job.name || job.id}`);
      await loadCron();
    } catch (err) {
      reportError(err);
    }
  }

  async function deleteJob(job) {
    if (!(await confirmAction(`删除定时任务「${job.name || job.id}」？此操作不可撤销。`, "删除"))) return;
    try {
      await api(`/api/cron/${encodeURIComponent(job.id)}`, { method: "DELETE" });
      toast("已删除");
      await loadCron();
    } catch (err) {
      reportError(err);
    }
  }

  async function enterCron() {
    renderCron(await api("/api/cron"));
  }

  function setupCron() {
    $("#cronTick").addEventListener("click", async () => {
      const btn = $("#cronTick");
      btn.disabled = true;
      try {
        const res = await api("/api/cron/tick", { method: "POST", body: {} });
        toast(res.status && res.status.last_error ? `巡检完成，但有错误：${res.status.last_error}` : `巡检完成，执行了 ${res.ran} 个任务`,
          res.status && res.status.last_error ? "error" : "info");
        await loadCron();
      } catch (err) {
        reportError(err);
      } finally {
        btn.disabled = false;
      }
    });
  }

  // ------------------------------------------------------------------
  // 6. 系统设置（AstrBot 风格全量可编辑配置）
  // ------------------------------------------------------------------

  function parseLines(text) {
    return String(text || "").split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
  }

  function parseCommaOrLines(text) {
    return String(text || "").split(/[\r\n,，]+/).map((s) => s.trim()).filter(Boolean);
  }

  let settingsTablist = null;

  function selectSettingsTab(key, { focus = false } = {}) {
    state.settings.tab = key;
    if (settingsTablist) settingsTablist.select(key, { focus });
  }

  function renderSyncState(meta) {
    const badgeEl = $("#setSyncState");
    const writable = !!meta.config_writable;
    const connected = !!meta.bridge_connected;
    if (meta.config_revision !== undefined && meta.config_revision !== null) {
      state.settings.revision = Number(meta.config_revision);
    }
    let text;
    let kind = "";
    if (writable && connected) {
      text = "config.json 可写入 · 桥接在线热同步";
      kind = "ok";
    } else if (writable) {
      text = "config.json 可写入 · 桥接离线（重连同步）";
      kind = "warn";
    } else if (connected) {
      text = "仅内存生效 · 桥接在线热同步";
      kind = "warn";
    } else {
      text = "仅内存生效 · 桥接离线";
    }
    if (state.settings.revision !== null && Number.isFinite(state.settings.revision)) {
      text += ` · rev #${state.settings.revision}`;
    }
    badgeEl.textContent = text;
    badgeEl.className = kind ? `badge ${kind}` : "badge";
  }

  function renderObservedHashes(hashesObj) {
    const box = $("#observedHashChips");
    box.replaceChildren();
    const entries = Object.entries(hashesObj || {});
    if (!entries.length) {
      box.append(el("span", { className: "muted small", text: "暂无观测（先在群里发一条消息）。也可在私聊发 /trust 获取 6 位验证码，在群里发出后自动绑定 dHash。" }));
      return;
    }
    for (const [nick, hash] of entries) {
      box.append(el("button", {
        className: "btn small mono",
        text: `+ ${nick}: ${hash}`,
        attrs: { type: "button", title: `将 ${hash} 加入管理员头像哈希` },
        on: {
          click: () => {
            const area = $("#setAdminHashes");
            const cur = parseLines(area.value).map((h) => h.toLowerCase());
            const low = String(hash || "").trim().toLowerCase();
            if (!low) return;
            if (!HASH_RE.test(low)) {
              toast(`头像哈希 ${low} 格式无效（应为 8 位 hex 或 d:+16 位 hex）`, "error");
              return;
            }
            if (!cur.includes(low)) {
              cur.push(low);
              area.value = cur.join("\n");
              toast(`已填入 ${nick} 的头像哈希 ${low}，点击下方保存生效`);
            } else {
              toast(`头像哈希 ${low} 已在列表中`);
            }
          },
        },
      }));
    }
  }

  function renderFullSettings(res) {
    renderSyncState(res);
    const s = res.settings || {};
    const ar = s.active_reply || {};
    const gc = s.group_context || {};
    const lim = s.limiter || {};
    const beh = s.behavior || {};

    // Tab 1: 触发与插话
    $("#setArEnable").checked = !!ar.enable;
    $("#setArCooldown").value = ar.cooldown_s ?? 90;
    $("#setArMin").value = ar.min_messages ?? 3;
    $("#setArProb").value = ar.probability ?? 0.22;
    $("#setArBoost").value = ar.question_boost ?? 0.18;
    $("#setArIgnoreNoise").checked = ar.ignore_url_only !== false;
    $("#setArWhitelist").value = (ar.whitelist || []).join("\n");
    $("#setBotNames").value = (s.bot_names || []).join("\n");
    $("#setWakePrefixes").value = (s.wake_prefixes || []).join(", ");
    $("#setFwdAll").checked = !!s.forward_all_group_messages;
    $("#setReplyOnQuote").checked = s.reply_on_quote_bot !== false;
    $("#setReplyWithQuote").checked = s.reply_with_quote !== false;
    $("#setReplyPrefix").value = s.reply_prefix || "";
    $("#setEmptyMention").value = s.empty_mention_reply || "";

    const gww = s.gww || {};
    $("#setGwwEnable").checked = !!gww.enable;
    $("#setGwwBase").value = gww.base_wait_s ?? 1.2;
    $("#setGwwExtend").value = gww.burst_extend_s ?? 1.0;
    $("#setGwwMax").value = gww.max_wait_s ?? 4.5;
    $("#setGwwMsgs").value = gww.max_messages ?? 6;

    // 注意：决策器的密钥永远不会由后端下发，这里既不渲染也不收集（只能留在 config.json）
    const dec = s.decider || {};
    $("#setDecEnable").checked = !!dec.enable;
    $("#setDecShadow").checked = !!dec.shadow_mode;
    $("#setDecModel").value = dec.model || "";
    $("#setDecUrl").value = dec.base_url || "";
    $("#setDecTimeout").value = dec.timeout_s ?? 6;
    $("#setDecConf").value = dec.min_confidence ?? 0.65;
    $("#setDecFatigueWin").value = dec.fatigue_window_s ?? 300;
    $("#setDecFatigueMax").value = dec.fatigue_max_replies ?? 3;
    $("#setDecTopics").value = (dec.interest_topics || []).join("\n");

    // Tab 2: 群上下文与记忆
    $("#setGcEnable").checked = gc.enable !== false;
    $("#setGcMax").value = gc.max_messages ?? 30;
    $("#setGcAlways").value = gc.always_include_recent ?? 16;
    $("#setGcMaxAge").value = gc.max_age_minutes ?? 180;
    $("#setGcIncludeBot").checked = gc.include_bot_replies !== false;
    $("#setGcTimestamps").checked = gc.include_timestamps !== false;
    $("#setGroupNameDisplay").checked = s.group_name_display !== false;
    $("#setDatetimePrompt").checked = s.datetime_system_prompt !== false;
    $("#setMaxHistory").value = s.max_history_messages ?? 30;
    $("#setPrivImgMerge").value = s.private_image_merge_s ?? 5.0;
    $("#setPrivTxtWait").value = s.private_text_wait_s ?? 2.0;
    $("#setGrpImgMerge").value = s.group_image_merge_s ?? 5.0;
    $("#setArchDays").value = s.group_archive_retention_days ?? 90;
    $("#setArchMax").value = s.group_archive_max_per_group ?? 50000;
    $("#setGpEnable").checked = !(s.group_profile && s.group_profile.enable === false);
    $("#setShareMem").checked = !!s.share_memory_in_group;
    const ic = s.image_cache || {};
    $("#setImgCacheEnable").checked = ic.enable !== false;
    $("#setImgCacheTtl").value = ic.ttl_days ?? 30;

    // Tab 3: 白名单与权限
    $("#setAllowedGroups").value = (s.allowed_groups || []).join("\n");
    $("#setAllowedPrivate").value = (s.allowed_private_users || []).join("\n");
    $("#setAdminUsers").value = (s.admin_users || []).join("\n");
    $("#setAdminHashes").value = (s.admin_avatar_hashes || []).join("\n");
    $("#setGroupAdminFull").checked = !!s.group_admin_full_tools;
    state.settings.groupAdminFull = !!s.group_admin_full_tools;
    $("#setExtraToolsets").value = (s.admin_extra_toolsets || []).join("\n");

    // Tab 4: 防封与限流
    const qm = String(lim.quiet_mode || "silent");
    for (const r of $$('#formLimiter input[name="quiet_mode"]')) r.checked = r.value === qm;
    $("#setQuietStart").value = lim.quiet_start || "00:00";
    $("#setQuietEnd").value = lim.quiet_end || "07:30";
    $("#setExemptDm").checked = lim.exempt_private_admin !== false;
    $("#setUserCd").value = lim.user_cooldown_s ?? 20;
    $("#setGrpBurst").value = lim.group_burst ?? 3;
    $("#setGrpPerMin").value = lim.group_per_minute ?? 4;
    $("#setGrpPerHour").value = lim.group_per_hour ?? 60;
    $("#setDailyQuota").value = lim.daily_quota ?? 400;
    $("#setBreakerCd").value = lim.breaker_cooldown_s ?? 1800;
    $("#setWebQuota").value = s.web_search_daily_quota ?? 0;

    // Tab 5: 拟人节奏与安全
    $("#setDomains").value = (beh.allowed_domains || []).join("\n");
    $("#setLinkPh").value = beh.link_placeholder ?? "[链接已省略]";
    $("#setRiskEnable").checked = beh.risk_check_enabled !== false;
    $("#setRiskWords").value = (beh.risk_words || []).join("\n");
    $("#setT2iEnable").checked = beh.t2i_enabled !== false;
    $("#setLongThresh").value = beh.long_text_threshold ?? 300;
    $("#setSplitEnable").checked = beh.split_enabled !== false;
    $("#setSplitMin").value = beh.split_min_chars ?? 40;
    $("#setSegHint").checked = !!s.seg_split_hint;
    $("#setPollInterval").value = s.poll_interval_s ?? 0.8;
    $("#setReadCps").value = beh.read_cps ?? 8.0;
    $("#setTypeCps").value = beh.type_cps ?? 4.0;
    const tr = Array.isArray(beh.think_range) && beh.think_range.length === 2 ? beh.think_range : [1.0, 3.0];
    $("#setThinkLo").value = tr[0];
    $("#setThinkHi").value = tr[1];
    $("#setMinDelay").value = beh.min_delay_s ?? 1.5;
    $("#setMaxDelay").value = beh.max_delay_s ?? 45.0;
    $("#setCronInterval").value = s.cron_tick_interval_s ?? 60.0;

    if (Array.isArray(s.bot_names) && s.bot_names.length) {
      $("#brandSub").textContent = `${s.bot_names.join(" / ")} · WeChat Agent`;
    }
    for (const f of $$("#sec-settings form")) clearFormErrors(f);
  }

  async function enterSettings() {
    const [settingsRes, ovRes] = await Promise.all([
      api("/api/settings"),
      api("/api/overview").catch(() => null),
    ]);
    renderFullSettings(settingsRes);
    // 观测哈希由 /api/overview 顶层字段 observed_avatar_hashes 提供（兼容旧版嵌套在 gateway 下的写法）
    const observed = ovRes
      ? (ovRes.observed_avatar_hashes || (ovRes.gateway && ovRes.gateway.observed_avatar_hashes) || {})
      : {};
    renderObservedHashes(observed);
    selectSettingsTab(state.settings.tab);
  }

  async function submitSettingsPatch(form, patch, label) {
    const btn = form.querySelector('button[type="submit"]');
    if (btn) btn.disabled = true;
    try {
      const res = await api("/api/settings/config", { method: "POST", body: patch });
      renderFullSettings({
        settings: res.settings,
        config_writable: res.config_writable,
        bridge_connected: !!res.bridge_connected,
        config_revision: res.config_revision,
      });
      let detail = res.config_saved ? "已写入 config.json" : "已应用到网关内存";
      let kind = "info";
      if (res.bridge_needed) {
        if (res.bridge_status === "synced" || res.bridge_synced) {
          detail += "并热同步到微信桥接";
        } else if (res.bridge_status === "rejected") {
          detail += `，但微信桥接拒绝热同步（${res.bridge_error || "可能是旧版桥接，需重启 wx-bridge"}）`;
          kind = "error";
        } else {
          detail += `（微信桥接当前离线，重连后自动同步）`;
        }
      }
      toast(`${label}已保存：${detail}`, kind);
    } catch (err) {
      reportError(err);
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  // 与 :user-invalid 同步 aria-invalid，避免首次加载就误报红框
  function setupFormValidation(root) {
    const supportsUserInvalid = typeof CSS !== "undefined" && CSS.supports && CSS.supports("selector(:user-invalid)");
    const syncField = (field) => {
      if (!field || !field.matches || !field.matches("input, select, textarea")) return;
      const errId = fieldErrorId(field);
      const hasCustomError = Boolean(errId && document.getElementById(errId));
      const nativeInvalid = supportsUserInvalid
        ? field.matches(":user-invalid")
        : field.classList.contains("user-invalid-fallback");
      field.setAttribute("aria-invalid", (hasCustomError || nativeInvalid) ? "true" : "false");
    };
    for (const f of root.querySelectorAll("input, select, textarea")) f.setAttribute("aria-invalid", "false");
    root.addEventListener("blur", (e) => {
      const t = e.target;
      if (!t || !t.matches || !t.matches("input, select, textarea")) return;
      if (!supportsUserInvalid) t.classList.toggle("user-invalid-fallback", !t.validity.valid);
      syncField(t);
    }, true);
    root.addEventListener("change", (e) => {
      const t = e.target;
      if (!t || !t.matches || !t.matches("input, select, textarea")) return;
      clearFieldErrorOnChange(t);
      if (!supportsUserInvalid) t.classList.toggle("user-invalid-fallback", !t.validity.valid);
      syncField(t);
    }, true);
    root.addEventListener("input", (e) => {
      const t = e.target;
      if (!t || !t.matches || !t.matches("input, select, textarea")) return;
      clearFieldError(t);
      if (!supportsUserInvalid && t.validity.valid) t.classList.remove("user-invalid-fallback");
      syncField(t);
    });
    root.addEventListener("invalid", (e) => {
      const t = e.target;
      if (!supportsUserInvalid && t && t.classList) t.classList.add("user-invalid-fallback");
      syncField(t);
    }, true);
  }

  function setupSettings() {
    const sec = $("#sec-settings");
    setupFormValidation(sec);

    settingsTablist = initTablist($("#settingsTabs"), {
      getKey: (tab) => tab.dataset.stab,
      onSelect: (_tab, key) => {
        state.settings.tab = key;
      },
    });

    $("#setReload").addEventListener("click", () => enterSettings().then(() => toast("已重新加载设置")).catch(reportError));
    $("#btnAllowAllDomains").addEventListener("click", () => {
      $("#setDomains").value = "*";
      toast("已填入 *（放行全部外链），点击下方保存按钮生效");
    });

    $("#formTrigger").addEventListener("submit", async (event) => {
      event.preventDefault();
      const form = event.currentTarget;
      clearFormErrors(form);
      let firstInvalid = null;
      const fail = (field, msg) => {
        setFieldError(field, msg);
        if (!firstInvalid) firstInvalid = field;
      };
      const botNames = parseLines($("#setBotNames").value);
      if (!botNames.length) {
        fail($("#setBotNames"), "请至少填写 1 个机器人昵称或 @ 触发名（每行一个）。");
      }
      const minMsgs = Number($("#setArMin").value);
      if (!Number.isInteger(minMsgs)) {
        fail($("#setArMin"), "最少间隔新消息数必须是 0 到 500 之间的整数，请去掉小数部分。");
      }
      const gwwMsgs = Number($("#setGwwMsgs").value);
      if (!Number.isInteger(gwwMsgs)) {
        fail($("#setGwwMsgs"), "单轮最多合并消息数必须是 1 到 50 之间的整数，请去掉小数部分。");
      }
      const fatigueMax = Number($("#setDecFatigueMax").value);
      if (!Number.isInteger(fatigueMax)) {
        fail($("#setDecFatigueMax"), "窗口内最多主动回复次数必须是 0 到 1000 之间的整数，请去掉小数部分。");
      }
      const topics = parseLines($("#setDecTopics").value);
      if (topics.length > 20 || topics.some((t) => t.length > 40)) {
        fail($("#setDecTopics"), "感兴趣的话题最多 20 条，每条不超过 40 字（每行一条），请删减或缩短超限条目。");
      }
      const decUrl = $("#setDecUrl").value.trim();
      if (decUrl && !/^https?:\/\/\S+$/i.test(decUrl)) {
        fail($("#setDecUrl"), "决策器接口地址请留空，或填写以 http:// / https:// 开头的完整地址（如 https://api.example.com/v1）。");
      }
      if (firstInvalid) {
        focusField(firstInvalid);
        return;
      }
      await submitSettingsPatch(form, {
        bot_names: botNames,
        wake_prefixes: parseCommaOrLines($("#setWakePrefixes").value),
        forward_all_group_messages: $("#setFwdAll").checked,
        reply_on_quote_bot: $("#setReplyOnQuote").checked,
        reply_with_quote: $("#setReplyWithQuote").checked,
        reply_prefix: $("#setReplyPrefix").value,
        empty_mention_reply: $("#setEmptyMention").value.trim(),
        active_reply: {
          enable: $("#setArEnable").checked,
          cooldown_s: Number($("#setArCooldown").value),
          min_messages: minMsgs,
          probability: Number($("#setArProb").value),
          question_boost: Number($("#setArBoost").value),
          ignore_url_only: $("#setArIgnoreNoise").checked,
          whitelist: parseLines($("#setArWhitelist").value),
        },
        gww: {
          enable: $("#setGwwEnable").checked,
          base_wait_s: Number($("#setGwwBase").value),
          burst_extend_s: Number($("#setGwwExtend").value),
          max_wait_s: Number($("#setGwwMax").value),
          max_messages: gwwMsgs,
        },
        decider: {
          enable: $("#setDecEnable").checked,
          shadow_mode: $("#setDecShadow").checked,
          model: $("#setDecModel").value.trim(),
          base_url: decUrl,
          timeout_s: Number($("#setDecTimeout").value),
          min_confidence: Number($("#setDecConf").value),
          fatigue_window_s: Number($("#setDecFatigueWin").value),
          fatigue_max_replies: fatigueMax,
          interest_topics: topics,
        },
      }, "触发与插话设置");
    });

    $("#formContext").addEventListener("submit", async (event) => {
      event.preventDefault();
      const form = event.currentTarget;
      clearFormErrors(form);
      const ints = [
        ["#setGcMax", "单轮最多注入条数", "0 - 100"],
        ["#setGcAlways", "保底近期连续窗口条数", "0 - 50"],
        ["#setGcMaxAge", "近期上下文最大时效", "0 - 10080"],
        ["#setMaxHistory", "短期会话最大消息数", "2 - 200"],
        ["#setArchDays", "SQLite 归档保留天数", "0 - 3650"],
        ["#setArchMax", "单群最大归档条数", "0 - 500000"],
        ["#setImgCacheTtl", "图片缓存保留天数", "0 - 3650"],
      ];
      let firstInvalid = null;
      for (const [sel, label, range] of ints) {
        const field = $(sel);
        if (!Number.isInteger(Number(field.value))) {
          setFieldError(field, `${label}必须是 ${range} 之间的整数，请去掉小数部分。`);
          if (!firstInvalid) firstInvalid = field;
        }
      }
      if (firstInvalid) {
        focusField(firstInvalid);
        return;
      }
      await submitSettingsPatch(form, {
        group_context: {
          enable: $("#setGcEnable").checked,
          max_messages: Number($("#setGcMax").value),
          always_include_recent: Number($("#setGcAlways").value),
          max_age_minutes: Number($("#setGcMaxAge").value),
          include_bot_replies: $("#setGcIncludeBot").checked,
          include_timestamps: $("#setGcTimestamps").checked,
        },
        group_name_display: $("#setGroupNameDisplay").checked,
        datetime_system_prompt: $("#setDatetimePrompt").checked,
        max_history_messages: Number($("#setMaxHistory").value),
        private_image_merge_s: Number($("#setPrivImgMerge").value),
        private_text_wait_s: Number($("#setPrivTxtWait").value),
        group_image_merge_s: Number($("#setGrpImgMerge").value),
        group_archive_retention_days: Number($("#setArchDays").value),
        group_archive_max_per_group: Number($("#setArchMax").value),
        share_memory_in_group: $("#setShareMem").checked,
        group_profile: { enable: $("#setGpEnable").checked },
        image_cache: {
          enable: $("#setImgCacheEnable").checked,
          ttl_days: Number($("#setImgCacheTtl").value),
        },
      }, "上下文与记忆设置");
    });

    $("#formAccess").addEventListener("submit", async (event) => {
      event.preventDefault();
      const form = event.currentTarget;
      clearFormErrors(form);
      let firstInvalid = null;
      const fail = (field, msg) => {
        setFieldError(field, msg);
        if (!firstInvalid) firstInvalid = field;
      };
      const groups = parseLines($("#setAllowedGroups").value);
      const admins = parseLines($("#setAdminUsers").value);
      const hashesField = $("#setAdminHashes");
      const hashes = parseLines(hashesField.value).map((h) => h.toLowerCase());
      const badHash = hashes.find((h) => !HASH_RE.test(h));
      if (badHash) {
        fail(hashesField, `头像哈希「${badHash}」格式无效，请输入 8 位十六进制（如 a1b2c3d4）或 d:+16 位十六进制（如 d:0123456789abcdef）。`);
      } else if (admins.length > 0 && hashes.length === 0) {
        fail(hashesField, "已配置管理员昵称时必须至少保留 1 个头像哈希（8 位十六进制或 d:+16 位十六进制），可在私聊发 /trust 自动绑定 dHash。");
      }
      const extraField = $("#setExtraToolsets");
      const extraToolsets = parseLines(extraField.value);
      if (extraToolsets.length > 20 || extraToolsets.some((t) => !/^[A-Za-z0-9_.-]{1,64}$/.test(t))) {
        fail(extraField, "额外工具集最多 20 个，每行 1 个，名称只能包含 1-64 位字母、数字、下划线、点或连字符（如 image_gen）。");
      }
      if (firstInvalid) {
        focusField(firstInvalid);
        return;
      }
      if (groups.length === 0) {
        const ok = await confirmAction("清空「允许监听的微信群名」后，桥接将监听微信里全部打开的群聊窗口，确定继续？", "确认清空");
        if (!ok) return;
      }
      if ($("#setGroupAdminFull").checked && !state.settings.groupAdminFull) {
        const ok = await confirmAction("开启后，通过校验的群管理员在群里 @ 机器人时将获得 Shell、文件读写与跨窗发信能力，与私聊同级。确定开启？", "确认开启");
        if (!ok) return;
      }
      await submitSettingsPatch(form, {
        allowed_groups: groups,
        allowed_private_users: parseLines($("#setAllowedPrivate").value),
        admin_users: admins,
        admin_avatar_hashes: hashes,
        group_admin_full_tools: $("#setGroupAdminFull").checked,
        admin_extra_toolsets: extraToolsets,
      }, "白名单与权限设置");
    });

    $("#formLimiter").addEventListener("submit", async (event) => {
      event.preventDefault();
      const form = event.currentTarget;
      clearFormErrors(form);
      const modeEl = form.querySelector('input[name="quiet_mode"]:checked');
      const burstField = $("#setGrpBurst");
      const perHourField = $("#setGrpPerHour");
      const dailyField = $("#setDailyQuota");
      const webQuotaField = $("#setWebQuota");
      const burst = Number(burstField.value);
      const perHour = Number(perHourField.value);
      const daily = Number(dailyField.value);
      const webQuota = Number(webQuotaField.value);
      let firstInvalid = null;
      const checkInt = (field, val, label, range) => {
        if (!Number.isInteger(val)) {
          setFieldError(field, `${label}必须是 ${range} 之间的整数，请去掉小数部分。`);
          if (!firstInvalid) firstInvalid = field;
        }
      };
      checkInt(burstField, burst, "单群突发容量", "1 - 100");
      checkInt(perHourField, perHour, "单群每小时硬上限", "1 - 5000");
      checkInt(dailyField, daily, "全局每日配额", "1 - 50000");
      checkInt(webQuotaField, webQuota, "每群每日联网搜索配额", "0 - 10000");
      if (firstInvalid) {
        focusField(firstInvalid);
        return;
      }
      await submitSettingsPatch(form, {
        web_search_daily_quota: webQuota,
        limiter: {
          quiet_mode: modeEl ? modeEl.value : "silent",
          quiet_start: $("#setQuietStart").value.trim(),
          quiet_end: $("#setQuietEnd").value.trim(),
          exempt_private_admin: $("#setExemptDm").checked,
          user_cooldown_s: Number($("#setUserCd").value),
          group_burst: burst,
          group_per_minute: Number($("#setGrpPerMin").value),
          group_per_hour: perHour,
          daily_quota: daily,
          breaker_cooldown_s: Number($("#setBreakerCd").value),
        },
      }, "防封与限流设置");
    });

    $("#setThinkHi").addEventListener("input", () => clearFieldError($("#setThinkLo")));
    $("#setMaxDelay").addEventListener("input", () => clearFieldError($("#setMinDelay")));

    $("#formBehavior").addEventListener("submit", async (event) => {
      event.preventDefault();
      const form = event.currentTarget;
      clearFormErrors(form);
      let firstInvalid = null;
      const fail = (field, msg) => {
        setFieldError(field, msg);
        if (!firstInvalid) firstInvalid = field;
      };
      const thinkLo = Number($("#setThinkLo").value);
      const thinkHi = Number($("#setThinkHi").value);
      const minD = Number($("#setMinDelay").value);
      const maxD = Number($("#setMaxDelay").value);
      const cronS = Number($("#setCronInterval").value);
      if (thinkLo > thinkHi) {
        fail($("#setThinkLo"), "思考最短耗时不能大于最长耗时，请调小最短耗时或调大最长耗时。");
      }
      if (minD > maxD) {
        fail($("#setMinDelay"), "最小发送延迟不能大于最大发送延迟，请调小最小延迟或调大最大延迟。");
      }
      if (cronS > 0 && cronS < 1) {
        fail($("#setCronInterval"), "Cron 巡检间隔必须为 0（关闭）或不小于 1 的整数秒（例如 60）。");
      }
      if (firstInvalid) {
        focusField(firstInvalid);
        return;
      }
      await submitSettingsPatch(form, {
        seg_split_hint: $("#setSegHint").checked,
        poll_interval_s: Number($("#setPollInterval").value),
        cron_tick_interval_s: cronS,
        behavior: {
          allowed_domains: parseLines($("#setDomains").value),
          link_placeholder: $("#setLinkPh").value,
          risk_check_enabled: $("#setRiskEnable").checked,
          risk_words: parseLines($("#setRiskWords").value),
          t2i_enabled: $("#setT2iEnable").checked,
          long_text_threshold: Number($("#setLongThresh").value),
          split_enabled: $("#setSplitEnable").checked,
          split_min_chars: Number($("#setSplitMin").value),
          read_cps: Number($("#setReadCps").value),
          type_cps: Number($("#setTypeCps").value),
          think_range: [thinkLo, thinkHi],
          min_delay_s: minD,
          max_delay_s: maxD,
        },
      }, "拟人节奏与安全设置");
    });
  }

  // ------------------------------------------------------------------
  // 6. 运行日志
  // ------------------------------------------------------------------

  async function loadLogs() {
    const view = $("#logView");
    const atBottom = view.scrollHeight - view.scrollTop - view.clientHeight < 40;
    const res = await api("/api/logs", { query: { source: state.log.source, lines: $("#logLines").value } });
    view.textContent = (res.lines || []).join("\n");
    $("#logMeta").textContent = res.exists
      ? `${res.source} · 最后 ${res.lines.length} 行（已自动脱敏）· ${new Date().toLocaleTimeString("zh-CN", { hour12: false })}`
      : `${res.source} 日志文件不存在（可在 config.json 的 dashboard.log_files 指定路径）`;
    if (atBottom) view.scrollTop = view.scrollHeight;
  }

  function syncLogTimer() {
    clearInterval(state.timers.logs);
    state.timers.logs = 0;
    if (state.section === "logs" && $("#logAuto").checked) {
      state.timers.logs = everyWhileVisible(loadLogs, 5000);
    }
  }

  async function enterLogs() {
    await loadLogs();
    syncLogTimer();
  }

  function setupLogs() {
    initTablist($("#logTabs"), {
      getKey: (tab) => tab.dataset.log,
      onSelect: (_tab, key) => {
        state.log.source = key;
        $("#logView").scrollTop = $("#logView").scrollHeight;
        return loadLogs();
      },
    });
    $("#logLines").addEventListener("change", () => loadLogs().catch(reportError));
    $("#logRefresh").addEventListener("click", () => loadLogs().catch(reportError));
    $("#logAuto").addEventListener("change", syncLogTimer);
    $("#logCopy").addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText($("#logView").textContent);
        toast("已复制到剪贴板");
      } catch {
        const range = document.createRange();
        range.selectNodeContents($("#logView"));
        const sel = window.getSelection();
        sel.removeAllRanges();
        sel.addRange(range);
        toast("无法直接写入剪贴板，已选中日志文本，请按 Ctrl+C 复制", "error");
      }
    });
  }

  // ------------------------------------------------------------------
  // 启动
  // ------------------------------------------------------------------

  function init() {
    for (const d of $$("dialog")) setupDialog(d);
    setupTheme();
    setupAuth();
    setupNav();
    setupOverview();
    setupArchive();
    setupModels();
    setupDocs();
    setupGroupProfiles();
    setupCron();
    setupSettings();
    setupLogs();
    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState === "visible" && state.authed && state.section === "overview") {
        loadOverview().catch(reportError);
      }
    });
    checkAuth();
  }

  init();
})();
