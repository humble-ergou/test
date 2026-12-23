(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const statusPill = $("statusPill");
  const statusText = $("statusText");
  const heroMessage = $("heroMessage");
  const metaDate = $("metaDate");
  const metaSale = $("metaSale");
  const metaLogin = $("metaLogin");
  const countdownCard = $("countdownCard");
  const countdownValue = $("countdownValue");
  const countdownSub = $("countdownSub");
  const btnStop = $("btnStop");
  const btnSave = $("btnSave");
  const btnClearLog = $("btnClearLog");
  const btnCopyUrl = $("btnCopyUrl");
  const inputDate = $("inputDate");
  const inputPassengers = $("inputPassengers");
  const inputAutoSubmit = $("inputAutoSubmit");
  const resultList = $("resultList");
  const resultSummary = $("resultSummary");
  const resultSub = $("resultSub");
  const logView = $("logView");
  const lastUpdate = $("lastUpdate");
  const taskMeta = $("taskMeta");
  const lanUrl = $("lanUrl");
  const footerTime = $("footerTime");
  const toast = $("toast");
  const saveHint = $("saveHint");

  const actionButtons = {
    login: $("btnLogin"),
    query: $("btnQuery"),
    run: $("btnRun"),
  };
  const actionState = {
    login: document.querySelector('[data-state-for="login"]'),
    query: document.querySelector('[data-state-for="query"]'),
    run: document.querySelector('[data-state-for="run"]'),
  };

  const state = {
    data: null,
    lastSeq: 0,
    formDirty: false,
    initialized: false,
    polling: false,
    lastQuerySignature: "",
    saleDeadlineMs: 0,
    onSale: false,
    connected: true,
    toastTimer: null,
    localAction: null,
  };

  const EMPTY_RESULT_HTML = `
    <div class="empty-state">
      <span class="empty-icon">
        <svg viewBox="0 0 32 32" fill="none" aria-hidden="true"><path d="M6 10h20v13H6zM9 23v3M23 23v3M10 14h12M10 18h5" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/></svg>
      </span>
      <span>还没有查询结果</span>
    </div>`;

  function escapeHtml(value) {
    return String(value == null ? "" : value)
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;")
      .replaceAll("'", "&#039;");
  }

  function showToast(message, type = "info") {
    window.clearTimeout(state.toastTimer);
    toast.textContent = message;
    toast.className = `toast show ${type}`;
    state.toastTimer = window.setTimeout(() => {
      toast.className = "toast";
    }, 3600);
  }

  async function api(path, body) {
    const response = await fetch(path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body || {}),
      cache: "no-store",
    });
    let data;
    try {
      data = await response.json();
    } catch (error) {
      throw new Error(`服务器返回异常（HTTP ${response.status}）`);
    }
    if (!response.ok || data.ok === false) {
      throw new Error(data.error || `请求失败（HTTP ${response.status}）`);
    }
    return data;
  }

  function collectSettings() {
    const travelDate = inputDate.value.trim();
    if (!travelDate) {
      throw new Error("请先选择乘车日期。");
    }
    const passengers = inputPassengers.value
      .split(/[,，;；\n]+/)
      .map((item) => item.trim())
      .filter(Boolean);
    if (inputAutoSubmit.checked && passengers.length === 0) {
      throw new Error("开启自动提交前，请先填写至少一位乘车人。");
    }
    return {
      travel_date: travelDate,
      passengers,
      auto_submit_order: inputAutoSubmit.checked,
    };
  }

  function fillForm(config) {
    if (!config) return;
    inputDate.value = config.travel_date || "";
    inputPassengers.value = (config.passengers || []).join(", ");
    inputAutoSubmit.checked = Boolean(config.auto_submit_order);
    if (state.data && state.data.today) {
      inputDate.min = state.data.today;
    }
    state.formDirty = false;
  }

  function setFormDisabled(disabled) {
    inputDate.disabled = disabled;
    inputPassengers.disabled = disabled;
    inputAutoSubmit.disabled = disabled;
    btnSave.disabled = disabled;
  }

  function shortTime(iso) {
    if (!iso) return "";
    return iso.length >= 19 ? iso.slice(11, 19) : iso;
  }

  function stageLabel(data) {
    if (!data.action) return "";
    if (data.action === "login") {
      return data.stage === "waiting_login" ? "等待登录" : "登录中";
    }
    if (data.action === "query") return "查询中";
    if (data.action === "run") {
      const mapping = {
        starting: "启动中",
        opening_login: "打开登录",
        waiting_launch: "等待启动",
        waiting_sale: "等待开售",
        waiting_login: "等待登录",
        polling: "监控中",
        found: "处理余票",
        booking_opened: "确认页已打开",
        stopping: "停止中",
      };
      return mapping[data.stage] || "运行中";
    }
    return "运行中";
  }

  function renderStatus(data) {
    let statusClass = "idle";
    let label = "待命";
    if (data.status === "running") {
      statusClass = "running";
      label = stageLabel(data) || "运行中";
    } else if (data.status === "done") {
      statusClass = "done";
      label = data.last_action === "query" ? "查询完成" : "已完成";
    } else if (data.status === "error") {
      statusClass = "error";
      label = "出错";
    }
    statusPill.className = `status-pill ${statusClass}`;
    statusText.textContent = label;
    heroMessage.textContent = data.message || "待命。";
  }

  function runActionLabel(action, data, active, success) {
    if (action === "login") {
      if (active) return data.stage === "waiting_login" ? "等待登录" : "登录中";
      if (success) return "已登录";
      return "开始";
    }
    if (action === "query") {
      if (active) return "查询中";
      if (success) return "已完成";
      return "查询";
    }
    if (action === "run") {
      if (success) return "确认页已打开";
      if (active) {
        const mapping = {
          starting: "启动中",
          waiting_launch: "等待启动",
          waiting_sale: "等待开售",
          waiting_login: "等待登录",
          polling: "监控中",
          found: "处理余票",
          booking_opened: "确认页已打开",
          stopping: "停止中",
        };
        return mapping[data.stage] || "运行中";
      }
      return "开始抢票";
    }
    return "";
  }

  function renderActions(data) {
    const busy = Boolean(data.busy);
    for (const key of Object.keys(actionButtons)) {
      const button = actionButtons[key];
      const active = data.action === key;
      let success = false;
      if (key === "login") success = !active && data.logged_in === true;
      if (key === "query") {
        success = !active && data.last_action === "query" && data.status === "done";
      }
      if (key === "run") {
        success = data.last_action === "run" && data.stage === "booking_opened";
      }
      button.classList.toggle("is-active", active);
      button.classList.toggle("is-success", success);
      button.disabled = busy;
      if (actionState[key]) {
        actionState[key].textContent = runActionLabel(key, data, active, success);
      }
    }
    btnStop.hidden = !data.can_stop;
    btnStop.disabled = !data.can_stop;
    setFormDisabled(busy);
  }

  function renderMeta(data) {
    const cfg = data.config || {};
    metaDate.textContent = cfg.travel_date || "--";
    metaSale.textContent = data.sale?.sale_text || "--";
    if (data.logged_in === true) {
      metaLogin.textContent = "已登录";
      metaLogin.classList.add("is-ok");
    } else if (data.logged_in === false) {
      metaLogin.textContent = "未登录";
      metaLogin.classList.remove("is-ok");
    } else {
      metaLogin.textContent = "未检查";
      metaLogin.classList.remove("is-ok");
    }

    if (data.started_at) {
      const stateText = data.busy
        ? `任务进行中 · 开始于 ${shortTime(data.started_at)}`
        : data.finished_at
          ? `上次任务 ${shortTime(data.started_at)} → ${shortTime(data.finished_at)}`
          : `开始于 ${shortTime(data.started_at)}`;
      taskMeta.textContent = stateText;
    } else {
      taskMeta.textContent = "尚未开始任务";
    }
    footerTime.textContent = data.server_time || "";
  }

  function formatRemaining(seconds) {
    const days = Math.floor(seconds / 86400);
    const hours = Math.floor((seconds % 86400) / 3600);
    const minutes = Math.floor((seconds % 3600) / 60);
    const secs = seconds % 60;
    if (days > 0) {
      return `${days}天 ${String(hours).padStart(2, "0")}:${String(minutes).padStart(2, "0")}`;
    }
    return `${String(hours).padStart(2, "0")}:${String(minutes).padStart(2, "0")}:${String(secs).padStart(2, "0")}`;
  }

  function tickCountdown() {
    if (!state.data) return;
    const sale = state.data.sale;
    if (!sale) return;
    if (sale.on_sale || state.onSale) {
      countdownCard.classList.add("on-sale");
      countdownValue.textContent = "已开售";
      countdownSub.textContent = "现在可以查询或开始抢票";
      return;
    }
    const remaining = Math.max(0, Math.floor((state.saleDeadlineMs - Date.now()) / 1000));
    if (remaining <= 0) {
      state.onSale = true;
      countdownCard.classList.add("on-sale");
      countdownValue.textContent = "已开售";
      countdownSub.textContent = "现在可以查询或开始抢票";
      return;
    }
    countdownCard.classList.remove("on-sale");
    countdownValue.textContent = formatRemaining(remaining);
    countdownSub.textContent =
      state.data.action === "run" ? "任务已启动" : "等待开售";
  }

  function updateCountdown(data) {
    state.onSale = Boolean(data.sale?.on_sale);
    state.saleDeadlineMs =
      Date.now() + Math.max(0, Number(data.sale?.remaining_seconds || 0)) * 1000;
    tickCountdown();
  }

  function toneClass(tone) {
    return tone === "error" ? "error" : tone === "warn" ? "warn" : tone === "success" ? "success" : "info";
  }

  function emptyResultMarkup(text) {
    return `
      <div class="empty-state">
        <span class="empty-icon">
          <svg viewBox="0 0 32 32" fill="none" aria-hidden="true"><path d="M6 10h20v13H6zM9 23v3M23 23v3M10 14h12M10 18h5" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/></svg>
        </span>
        <span>${escapeHtml(text)}</span>
      </div>`;
  }

  function renderResults(data) {
    const query = data.query;
    if (!query) {
      resultSummary.textContent = "";
      resultSub.textContent =
        data.action === "query" ? "正在向 12306 查询，请稍候…" : "点击“查询余票”查看当前结果";
      resultList.innerHTML =
        data.action === "query" ? emptyResultMarkup("正在查询 12306，请稍候…") : EMPTY_RESULT_HTML;
      return;
    }

    resultSub.textContent = `查询于 ${query.generated_at || ""} · 乘车日 ${query.date || ""}`;
    if (query.kind === "not_on_sale") {
      const saleText = data.sale?.sale_text || "开售日";
      resultSummary.textContent = "尚未起售";
      resultList.innerHTML = `
        <div class="result-notice">
          <span class="notice-mark">i</span>
          <span>该日期当前尚未起售或超出预售期。官方起售时间：<strong>${escapeHtml(saleText)}</strong>。可以点“开始抢票”让脚本提前等待。</span>
        </div>`;
      return;
    }
    if (query.kind === "error") {
      resultSummary.textContent = "查询出错";
      resultList.innerHTML = `
        <div class="result-notice error">
          <span class="notice-mark">!</span>
          <span>${escapeHtml(query.message || "查询失败，请查看日志。")}</span>
        </div>`;
      return;
    }

    const trains = query.trains || [];
    const availableCount = Number(query.available_count || 0);
    resultSummary.textContent = trains.length
      ? `${availableCount} 趟可订 / 共 ${trains.length} 趟`
      : "0 趟";
    if (!trains.length) {
      resultList.innerHTML = emptyResultMarkup("没有符合时间、区间要求的直达车次。");
      return;
    }

    resultList.innerHTML = trains
      .map((train) => {
        const available = Boolean(train.available);
        const seatText = train.seat_text || "无";
        return `
          <article class="train-card ${available ? "available" : "unavailable"}">
            <div class="train-top">
              <span class="train-code">${escapeHtml(train.code)}</span>
              <span class="seat-badge">二等座 ${escapeHtml(seatText)}${available ? " · 可订" : ""}</span>
            </div>
            <div class="train-route">
              <div class="station">
                <strong>${escapeHtml(train.from_name)}</strong>
                <small>${escapeHtml(train.depart)}</small>
              </div>
              <div class="route-mid">
                <span>${escapeHtml(train.duration)}</span>
                <div class="route-line"></div>
                <span>直达</span>
              </div>
              <div class="station right">
                <strong>${escapeHtml(train.to_name)}</strong>
                <small>${escapeHtml(train.arrive)}</small>
              </div>
            </div>
            <p class="train-note">${available ? "二等座有真实余票；点“开始抢票”后会重新在官方页面确认并点预订。" : "当前没有可订二等座；候补不计为余票。"}</p>
          </article>`;
      })
      .join("");
  }

  function appendLogs(entries) {
    if (!entries || !entries.length) return;
    const placeholder = logView.querySelector(".log-placeholder");
    if (placeholder) placeholder.remove();
    const nearBottom =
      logView.scrollHeight - logView.scrollTop - logView.clientHeight < 110;
    const fragment = document.createDocumentFragment();
    for (const entry of entries) {
      const row = document.createElement("div");
      row.className = `log-line level-${entry.level || "info"}`;
      const time = document.createElement("span");
      time.className = "log-time";
      time.textContent = entry.time || "";
      const text = document.createElement("span");
      text.className = "log-text";
      text.textContent = entry.text || "";
      row.append(time, text);
      fragment.appendChild(row);
    }
    logView.appendChild(fragment);
    while (logView.children.length > 800) {
      logView.removeChild(logView.firstElementChild);
    }
    if (nearBottom) {
      logView.scrollTop = logView.scrollHeight;
    }
    lastUpdate.textContent = `最近刷新 ${new Date().toLocaleTimeString("zh-CN", { hour12: false })}`;
  }

  function renderPhone(data) {
    const lan = (data.urls?.lan || [])[0];
    const local = data.urls?.local;
    if (lan) {
      lanUrl.textContent = lan;
      lanUrl.dataset.url = lan;
      btnCopyUrl.disabled = false;
    } else if (local) {
      lanUrl.textContent = `仅本机可访问：${local}`;
      lanUrl.dataset.url = local;
      btnCopyUrl.disabled = false;
    } else {
      lanUrl.textContent = "正在获取手机访问地址…";
      btnCopyUrl.disabled = true;
    }
  }

  function queryToast(query) {
    if (!query) return;
    if (query.kind === "not_on_sale") {
      showToast("该日期尚未起售，可点“开始抢票”提前等待。", "info");
    } else if (query.kind === "error") {
      showToast(query.message || "查询失败。", "error");
    } else if (query.available_count > 0) {
      showToast(`查询完成：${query.available_count} 趟二等座可订。`, "success");
    } else {
      showToast("查询完成：当前没有可订二等座。", "info");
    }
  }

  function render(data) {
    const wasInitialized = state.initialized;
    state.data = data;
    if (data.seq < state.lastSeq) {
      state.lastSeq = 0;
      logView.innerHTML = "";
    }
    if (!state.initialized) {
      state.initialized = true;
      if (!state.formDirty) fillForm(data.config);
    } else if (!state.formDirty) {
      fillForm(data.config);
    }
    if (!state.formDirty && data.today) {
      inputDate.min = data.today;
    }

    renderStatus(data);
    renderActions(data);
    renderMeta(data);
    renderResults(data);
    renderPhone(data);
    updateCountdown(data);

    const querySignature = data.query
      ? `${data.query.kind}|${data.query.generated_at}|${data.query.available_count}|${data.query.date}`
      : "";
    if (data.query && querySignature !== state.lastQuerySignature) {
      if (wasInitialized) {
        queryToast(data.query);
      }
      state.lastQuerySignature = querySignature;
    }
    if (!data.query) {
      state.lastQuerySignature = "";
    }

    if (data.logs && data.logs.length) {
      appendLogs(data.logs);
    }
    if (typeof data.seq === "number" && data.seq > state.lastSeq) {
      state.lastSeq = data.seq;
    }

    if (!state.connected) {
      state.connected = true;
      showToast("已重新连接本地服务。", "success");
    }
  }

  async function refreshState(showError = false) {
    try {
      const response = await fetch(`/api/state?since=${state.lastSeq}`, {
        cache: "no-store",
      });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const data = await response.json();
      render(data);
      return true;
    } catch (error) {
      if (state.connected) {
        state.connected = false;
        statusPill.className = "status-pill error";
        statusText.textContent = "服务已断开";
        heroMessage.textContent =
          "连不上本地服务。请确认“启动界面”的黑窗口还在运行，然后再刷新页面。";
        for (const button of Object.values(actionButtons)) button.disabled = true;
        btnStop.hidden = true;
        setFormDisabled(true);
      }
      if (showError) showToast("刷新状态失败，请查看本地服务窗口。", "error");
      return false;
    }
  }

  async function pollLoop() {
    if (state.polling) return;
    state.polling = true;
    try {
      await refreshState();
    } finally {
      state.polling = false;
      window.setTimeout(pollLoop, 780);
    }
  }

  async function doAction(action) {
    if (!state.data || state.data.busy) return;
    const button = actionButtons[action];
    if (!button) return;
    let body = {};
    try {
      if (action !== "login") {
        body = collectSettings();
      }
    } catch (error) {
      showToast(error.message, "error");
      return;
    }

    const originalText = actionState[action]?.textContent || "";
    button.classList.add("is-active");
    for (const item of Object.values(actionButtons)) item.disabled = true;
    btnSave.disabled = true;
    if (actionState[action]) actionState[action].textContent = "启动中";
    try {
      const data = await api(`/api/${action}`, body);
      if (action !== "login") {
        state.formDirty = false;
        saveHint.textContent = "已应用当前设置";
      }
      state.lastSeq = 0;
      state.lastQuerySignature = "";
      logView.innerHTML = '<div class="log-placeholder">正在启动任务…</div>';
      showToast(data.message || "任务已启动。", "success");
      await refreshState();
    } catch (error) {
      button.classList.remove("is-active");
      if (actionState[action]) actionState[action].textContent = originalText;
      showToast(error.message, "error");
      await refreshState();
    }
  }

  async function saveSettings() {
    if (!state.data || state.data.busy) return;
    let body;
    try {
      body = collectSettings();
    } catch (error) {
      showToast(error.message, "error");
      return;
    }
    btnSave.disabled = true;
    try {
      const data = await api("/api/config", body);
      state.formDirty = false;
      saveHint.textContent = "设置已保存";
      showToast("设置已保存。", "success");
      await refreshState();
    } catch (error) {
      showToast(error.message, "error");
    } finally {
      btnSave.disabled = false;
    }
  }

  async function stopTask() {
    if (!state.data || !state.data.can_stop) return;
    const ok = window.confirm("确定停止当前任务？浏览器里的预订/支付页面也会一起关闭。");
    if (!ok) return;
    try {
      const data = await api("/api/stop", {});
      showToast(data.message || "已发送停止指令。", "info");
      btnStop.disabled = true;
      await refreshState();
    } catch (error) {
      showToast(error.message, "error");
      await refreshState();
    }
  }

  async function copyLanUrl() {
    const url = lanUrl.dataset.url || lanUrl.textContent;
    if (!url || !url.startsWith("http")) {
      showToast("还没有可复制的手机地址。", "error");
      return;
    }
    try {
      if (navigator.clipboard && window.isSecureContext) {
        await navigator.clipboard.writeText(url);
      } else {
        const area = document.createElement("textarea");
        area.value = url;
        area.style.position = "fixed";
        area.style.opacity = "0";
        document.body.appendChild(area);
        area.select();
        document.execCommand("copy");
        area.remove();
      }
      showToast("手机访问地址已复制。", "success");
    } catch (error) {
      showToast(url, "info");
    }
  }

  function clearLogView() {
    logView.innerHTML =
      '<div class="log-placeholder">界面日志已清空，服务端仍会继续运行并接收新日志。</div>';
    showToast("已清空界面日志。", "info");
  }

  for (const [action, button] of Object.entries(actionButtons)) {
    button.addEventListener("click", () => doAction(action));
  }
  btnStop.addEventListener("click", stopTask);
  btnSave.addEventListener("click", saveSettings);
  btnClearLog.addEventListener("click", clearLogView);
  btnCopyUrl.addEventListener("click", copyLanUrl);

  for (const element of [inputDate, inputPassengers, inputAutoSubmit]) {
    element.addEventListener("input", () => {
      state.formDirty = true;
      saveHint.textContent = "有未保存的更改";
    });
    element.addEventListener("change", () => {
      state.formDirty = true;
      saveHint.textContent = "有未保存的更改";
    });
  }

  window.addEventListener("online", () => {
    refreshState();
  });
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) refreshState();
  });

  window.setInterval(tickCountdown, 1000);
  refreshState(true).finally(() => {
    window.setTimeout(pollLoop, 780);
  });
})();
