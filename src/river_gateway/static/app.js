(() => {
  "use strict";

  const STORAGE_KEYS = {
    theme: "rpg_theme",
    gatewayKey: "rpg_gateway_key",
  };

  const STATUS_LABELS = {
    healthy: "可用",
    cooldown: "冷却中",
    needs_reauth: "需重新授权",
    blocked: "受限/封禁",
    disabled: "已禁用",
  };

  const EVENT_LABELS = {
    failover: "自动切换",
    cooldown: "触发限流",
    login: "账号登录",
    logout: "移除账号",
    manual_switch: "手动切换",
    error: "异常",
    sharing: "数据共享",
  };

  const ERROR_HINTS = {
    sharing_required: "该账号尚未开启数据共享，点击卡片上的「同意数据共享」即可自动开启。",
    client_required: "上游拒绝默认客户端标识，请确认 RIVER_USER_AGENT 配置。",
    terms_required: "请先在官方 River 客户端确认最新服务条款。",
    quota_exhausted: "配额已耗尽，网关已自动切换至其他可用账号。",
    capacity_exhausted: "上游容量紧张，已进入临时冷却。",
    reauth_required: "令牌已失效，请重新添加/授权该账号。",
  };

  const state = {
    view: "accounts",
    status: null,
    pool: null,
    models: [],
    gatewayKey: localStorage.getItem(STORAGE_KEYS.gatewayKey) || "",
    snippetLang: "python",
    loginPollTimer: null,
    autoRefreshTimer: null,
    sharingPending: new Set(),
  };

  const $ = (id) => document.getElementById(id);
  const els = {
    versionTag: $("version-tag"),
    navPills: document.querySelectorAll(".nav-pill"),
    navAccountsCount: $("nav-accounts-count"),
    navModelsCount: $("nav-models-count"),
    gatewayKeyBtn: $("gateway-key-btn"),
    gatewayKeyDot: $("gateway-key-dot"),
    gatewayKeyLabel: $("gateway-key-label"),
    themeToggle: $("theme-toggle"),
    addAccountTopBtn: $("add-account-top-btn"),
    addAccountSecBtn: $("add-account-sec-btn"),

    keyRequiredBanner: $("key-required-banner"),
    bannerKeyBtn: $("banner-key-btn"),
    oauthPendingBanner: $("oauth-pending-banner"),
    oauthPendingText: $("oauth-pending-text"),
    oauthPendingLink: $("oauth-pending-link"),

    kpiHealthy: $("kpi-healthy"),
    kpiPoolBadge: $("kpi-pool-badge"),
    kpiPoolSub: $("kpi-pool-sub"),
    kpiAvgQuota: $("kpi-avg-quota"),
    kpiQuotaSource: $("kpi-quota-source"),
    kpiQuotaBar: $("kpi-quota-bar"),
    kpiActiveAccount: $("kpi-active-account"),
    strategySelect: $("strategy-select"),
    kpiTotalTokens: $("kpi-total-tokens"),
    kpiTotalRequests: $("kpi-total-requests"),

    refreshAllBtn: $("refresh-all-btn"),
    accountsGrid: $("accounts-grid"),
    eventsList: $("events-list"),

    modelsSearch: $("models-search"),
    modelsReloadBtn: $("models-reload-btn"),
    modelsTbody: $("models-tbody"),

    snippetBaseUrl: $("snippet-base-url"),
    snippetModelName: $("snippet-model-name"),
    snippetAuthMode: $("snippet-auth-mode"),
    snippetTabs: document.querySelectorAll(".snippet-tab"),
    snippetTitle: $("snippet-title"),
    snippetCode: $("snippet-code"),
    copySnippetBtn: $("copy-snippet-btn"),

    addAccountModal: $("add-account-modal"),
    newAccountLabel: $("new-account-label"),
    addAccountFeedback: $("add-account-feedback"),
    confirmAddAccountBtn: $("confirm-add-account-btn"),

    editAccountModal: $("edit-account-modal"),
    editAccountId: $("edit-account-id"),
    editAccountLabel: $("edit-account-label"),
    editAccountEnabled: $("edit-account-enabled"),
    editBudgetRequests: $("edit-budget-requests"),
    editBudgetTokens: $("edit-budget-tokens"),
    saveEditAccountBtn: $("save-edit-account-btn"),

    gatewayKeyModal: $("gateway-key-modal"),
    gatewayKeyInput: $("gateway-key-input"),
    keyFeedback: $("key-feedback"),
    saveGatewayKeyBtn: $("save-gateway-key-btn"),

    toastContainer: $("toast-container"),
  };

  function escapeHtml(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function showToast(message) {
    const el = document.createElement("div");
    el.className = "toast";
    el.textContent = message;
    els.toastContainer.appendChild(el);
    setTimeout(() => el.remove(), 2600);
  }

  async function copyText(text, label = "已复制") {
    try {
      await navigator.clipboard.writeText(text);
      showToast(label);
    } catch {
      showToast("复制失败，请手动复制");
    }
  }

  function authHeaders(extra = {}) {
    const headers = { ...extra };
    if (state.gatewayKey) {
      headers["Authorization"] = `Bearer ${state.gatewayKey}`;
    }
    return headers;
  }

  function formatNumber(n) {
    const num = Number(n || 0);
    if (num >= 1_000_000) return `${(num / 1_000_000).toFixed(2)}M`;
    if (num >= 10_000) return `${(num / 1_000).toFixed(1)}K`;
    return num.toLocaleString("zh-CN");
  }

  function formatCountdown(seconds) {
    const s = Math.max(0, Math.ceil(Number(seconds || 0)));
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    const rem = s % 60;
    if (h > 0) return `${h}h ${String(m).padStart(2, "0")}m`;
    return `${String(m).padStart(2, "0")}:${String(rem).padStart(2, "0")}`;
  }

  function formatRelativeTime(ts) {
    if (!ts) return "未使用";
    const diff = Math.max(0, Math.floor(Date.now() / 1000 - ts));
    if (diff < 10) return "刚刚";
    if (diff < 60) return `${diff} 秒前`;
    if (diff < 3600) return `${Math.floor(diff / 60)} 分钟前`;
    if (diff < 86400) return `${Math.floor(diff / 3600)} 小时前`;
    return new Date(ts * 1000).toLocaleDateString("zh-CN");
  }

  function formatClock(ts) {
    if (!ts) return "—";
    return new Date(ts * 1000).toLocaleTimeString("zh-CN", { hour12: false });
  }

  function barClassForPct(pct) {
    if (pct === null || pct === undefined) return "bar-neutral";
    if (pct >= 50) return "bar-high";
    if (pct >= 20) return "bar-mid";
    return "bar-low";
  }

  function wireForOwner(owner) {
    const normalized = String(owner || "").trim().toLowerCase();
    if (normalized === "anthropic") return "messages";
    if (normalized === "gemini") return "interactions";
    return "responses";
  }

  function wireLabel(wire) {
    if (wire === "messages") return "Messages";
    if (wire === "interactions") return "Interactions";
    return "Responses";
  }

  // Theme
  function initTheme() {
    const saved = localStorage.getItem(STORAGE_KEYS.theme);
    const prefersDark =
      window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches;
    document.documentElement.setAttribute("data-theme", saved || (prefersDark ? "dark" : "light"));
  }

  function toggleTheme() {
    const current = document.documentElement.getAttribute("data-theme") || "light";
    const next = current === "dark" ? "light" : "dark";
    document.documentElement.setAttribute("data-theme", next);
    localStorage.setItem(STORAGE_KEYS.theme, next);
  }

  // View Switching
  function switchView(name) {
    state.view = name;
    els.navPills.forEach((btn) => btn.classList.toggle("active", btn.dataset.view === name));
    document.querySelectorAll(".view").forEach((sec) => {
      sec.classList.toggle("active", sec.id === `view-${name}`);
    });
    if (name === "models") {
      if (state.models.length === 0) fetchModels(true);
      renderModelsTable();
    } else if (name === "integration") {
      renderIntegrationSnippets();
    }
  }

  // Modals
  function openModal(id) {
    const modal = $(id);
    if (modal) modal.hidden = false;
  }

  function closeModal(id) {
    const modal = $(id);
    if (modal) modal.hidden = true;
  }

  function setFeedback(el, msg, type) {
    if (!msg) {
      el.hidden = true;
      el.textContent = "";
      return;
    }
    el.hidden = false;
    el.className = `inline-feedback ${type}`;
    el.textContent = msg;
  }

  // Status & Pool Fetch
  async function fetchStatus() {
    try {
      const res = await fetch("/api/status", { headers: authHeaders() });
      const data = await res.json();
      state.status = data;
      state.pool = data.pool || null;
      renderAll();
      return data;
    } catch (err) {
      showToast(`无法连接网关：${err.message}`);
      return null;
    }
  }

  function renderAll() {
    const st = state.status;
    if (!st) return;

    if (st.version) els.versionTag.textContent = `v${st.version}`;

    const locked = Boolean(st.gateway_key_required && !st.gateway_key_valid);
    els.keyRequiredBanner.hidden = !locked;
    els.gatewayKeyDot.className = `status-dot ${
      locked ? "err" : st.gateway_key_required ? "ok" : "warn"
    }`;
    els.gatewayKeyLabel.textContent = locked
      ? "需要密钥"
      : st.gateway_key_required
      ? "密钥已验证"
      : "未设密钥";

    if (st.login_in_progress && st.login_url) {
      els.oauthPendingBanner.hidden = false;
      els.oauthPendingLink.href = st.login_url;
      els.oauthPendingText.textContent = st.login_label
        ? `正在为「${st.login_label}」等待浏览器 OAuth 回调…`
        : "请在打开的浏览器标签页中完成登录，完成后本页将自动刷新。";
      startLoginPolling();
    } else {
      els.oauthPendingBanner.hidden = true;
    }

    renderDashboard();
    if (state.view === "integration") renderIntegrationSnippets();
  }

  function renderDashboard() {
    const pool = state.pool;
    if (!pool) {
      els.navAccountsCount.textContent = "0";
      els.accountsGrid.innerHTML = `
        <div class="card empty-pool-card">
          <h3>请先解锁本地网关</h3>
          <p>当前服务端要求提供 GATEWAY_API_KEY 后才可查看账号池与额度信息。</p>
        </div>
      `;
      return;
    }

    const { summary, accounts, events, strategy, active_account_label } = pool;
    els.navAccountsCount.textContent = String(summary.total);

    // KPI 1: Healthy / Total
    els.kpiHealthy.textContent = `${summary.healthy} / ${summary.total}`;
    els.kpiPoolSub.textContent = `冷却中 ${summary.cooldown} · 异常 ${summary.error}`;
    if (summary.total === 0) {
      els.kpiPoolBadge.textContent = "未添加";
      els.kpiPoolBadge.className = "kpi-pill pill-warn";
    } else if (summary.healthy > 0) {
      els.kpiPoolBadge.textContent = "可用";
      els.kpiPoolBadge.className = "kpi-pill pill-ok";
    } else {
      els.kpiPoolBadge.textContent = "全部受限";
      els.kpiPoolBadge.className = "kpi-pill pill-err";
    }

    // KPI 2: Average Remaining Quota
    const avgPct = summary.average_remaining_percent;
    if (avgPct !== null && avgPct !== undefined) {
      els.kpiAvgQuota.textContent = `${avgPct.toFixed(1)}%`;
      els.kpiQuotaSource.textContent = "综合剩余额度";
      els.kpiQuotaBar.style.width = `${Math.max(0, Math.min(100, avgPct))}%`;
      els.kpiQuotaBar.className = `mini-progress-bar ${barClassForPct(avgPct)}`;
    } else {
      els.kpiAvgQuota.textContent = summary.healthy > 0 ? "正常" : "—";
      els.kpiQuotaSource.textContent =
        summary.total > 0 ? "待请求或设置预算" : "暂无账号";
      els.kpiQuotaBar.style.width = summary.healthy > 0 ? "100%" : "0%";
      els.kpiQuotaBar.className = "mini-progress-bar bar-neutral";
    }

    // KPI 3: Active Account & Strategy
    els.kpiActiveAccount.textContent = active_account_label || "未选择";
    els.strategySelect.value = strategy || "priority";

    // KPI 4: Totals
    els.kpiTotalTokens.textContent = formatNumber(summary.total_tokens);
    els.kpiTotalRequests.textContent = `累计请求 ${formatNumber(summary.total_requests)} 次`;

    // Accounts Cards
    if (!accounts || accounts.length === 0) {
      els.accountsGrid.innerHTML = `
        <div class="card empty-pool-card">
          <div class="empty-pool-icon">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
              <path d="M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2"></path>
              <circle cx="9" cy="7" r="4"></circle>
              <line x1="19" y1="8" x2="19" y2="14"></line>
              <line x1="22" y1="11" x2="16" y2="11"></line>
            </svg>
          </div>
          <h3>尚未添加任何 River 账号</h3>
          <p>点击下方按钮通过浏览器 OAuth 登录一个或多个 River 账号。网关将在主账号配额耗尽或触发限流时自动切换至备用账号。</p>
          <button class="btn-primary" id="empty-add-account-btn">+ 添加第一个 River 账号</button>
        </div>
      `;
    } else {
      els.accountsGrid.innerHTML = accounts.map(renderAccountCard).join("");
    }

    // Events Log
    if (!events || events.length === 0) {
      els.eventsList.innerHTML = `<div class="events-empty">暂无自动切换或调度事件</div>`;
    } else {
      els.eventsList.innerHTML = events
        .map(
          (ev) => `
          <div class="event-row">
            <span class="event-time">${formatClock(ev.timestamp)}</span>
            <span class="event-tag tag-${escapeHtml(ev.kind)}">${escapeHtml(
            EVENT_LABELS[ev.kind] || ev.kind
          )}</span>
            <span>${escapeHtml(ev.reason)}</span>
          </div>
        `
        )
        .join("");
    }
  }

  function renderAccountCard(acc) {
    const statusLabel =
      acc.status === "cooldown"
        ? `冷却中 ${formatCountdown(acc.cooldown_remaining_seconds)}`
        : STATUS_LABELS[acc.status] || acc.status;

    const pct = acc.remaining_percent;
    const quota = acc.quota || {};
    const stats = acc.stats || {};
    const successRate =
      stats.total_requests > 0
        ? `${Math.round((stats.success_requests / stats.total_requests) * 100)}%`
        : "—";

    // Build Quota Panel
    const subRows = [];
    if (quota.tokens_limit && quota.tokens_remaining !== null) {
      const resetTxt = quota.tokens_reset_at
        ? ` · 重置 ${formatClock(quota.tokens_reset_at)}`
        : "";
      subRows.push(`
        <div class="quota-sub-row">
          <span>上游 Token 剩余</span>
          <code>${formatNumber(quota.tokens_remaining)} / ${formatNumber(quota.tokens_limit)}${resetTxt}</code>
        </div>
      `);
    }
    if (quota.requests_limit && quota.requests_remaining !== null) {
      const resetTxt = quota.requests_reset_at
        ? ` · 重置 ${formatClock(quota.requests_reset_at)}`
        : "";
      subRows.push(`
        <div class="quota-sub-row">
          <span>上游请求剩余</span>
          <code>${formatNumber(quota.requests_remaining)} / ${formatNumber(quota.requests_limit)}${resetTxt}</code>
        </div>
      `);
    }
    if (acc.quota_source === "local_budget") {
      if (quota.budget_tokens) {
        const rem = Math.max(0, quota.budget_tokens - (stats.total_tokens || 0));
        subRows.push(`
          <div class="quota-sub-row">
            <span>本地 Token 预算剩余</span>
            <code>${formatNumber(rem)} / ${formatNumber(quota.budget_tokens)}</code>
          </div>
        `);
      }
      if (quota.budget_requests) {
        const rem = Math.max(0, quota.budget_requests - (stats.total_requests || 0));
        subRows.push(`
          <div class="quota-sub-row">
            <span>本地请求预算剩余</span>
            <code>${formatNumber(rem)} / ${formatNumber(quota.budget_requests)}</code>
          </div>
        `);
      }
    }

    const quotaSourceTag =
      acc.quota_source === "upstream_headers"
        ? "上游实时限额"
        : acc.quota_source === "local_budget"
        ? "本地参考预算"
        : acc.status === "cooldown"
        ? "配额冷却中"
        : "实时状态";

    const pctDisplay =
      pct !== null && pct !== undefined
        ? `${pct.toFixed(1)}%`
        : acc.status === "healthy"
        ? "可用"
        : statusLabel;

    const barWidth =
      pct !== null && pct !== undefined
        ? Math.max(0, Math.min(100, pct))
        : acc.status === "healthy"
        ? 100
        : 0;

    const errorHtml = acc.last_error_code
      ? `
        <div class="acc-error">
          <strong>${escapeHtml(acc.last_error_code)}</strong>：${escapeHtml(
          acc.last_error_message || ""
        )}
          ${
            ERROR_HINTS[acc.last_error_code]
              ? `<div style="margin-top:3px;color:var(--text-secondary)">${escapeHtml(
                  ERROR_HINTS[acc.last_error_code]
                )}</div>`
              : ""
          }
        </div>
      `
      : "";

    return `
      <article class="card account-card ${acc.is_active ? "is-active" : ""} ${
      acc.enabled ? "" : "is-disabled"
    }" data-acc-id="${escapeHtml(acc.id)}">
        <div class="acc-header">
          <div class="acc-title-block">
            <div class="acc-title-row">
              <span class="acc-name">${escapeHtml(acc.label)}</span>
              ${acc.is_active ? '<span class="active-badge">当前主账号</span>' : ""}
            </div>
            <div class="acc-identity">${escapeHtml(
              acc.identity || `ID: ${acc.id}`
            )} · 最近使用：${formatRelativeTime(acc.last_used_at)}</div>
          </div>
          <span class="status-badge status-${escapeHtml(acc.status)}">${escapeHtml(
      statusLabel
    )}</span>
        </div>

        <div class="quota-panel">
          <div class="quota-main-row">
            <span class="quota-main-label">剩余额度（${quotaSourceTag}）</span>
            <span class="quota-main-pct">${escapeHtml(pctDisplay)}</span>
          </div>
          <div class="quota-bar-track">
            <div class="quota-bar-fill ${barClassForPct(pct)}" style="width: ${barWidth}%"></div>
          </div>
          ${
            subRows.length > 0
              ? `<div class="quota-details">${subRows.join("")}</div>`
              : `<div class="quota-empty-hint">
                  <span>${
                    acc.status === "cooldown"
                      ? `预计 ${formatCountdown(acc.cooldown_remaining_seconds)} 后自动恢复参与调度`
                      : "上游未返回限额头；可点击「刷新额度」探测或设置本地参考预算"
                  }</span>
                </div>`
          }
        </div>

        <div class="stats-strip">
          <div class="stat-cell"><span>总请求</span><strong>${formatNumber(
            stats.total_requests
          )}</strong></div>
          <div class="stat-cell"><span>成功率</span><strong>${successRate}</strong></div>
          <div class="stat-cell"><span>Token 消耗</span><strong>${formatNumber(
            stats.total_tokens
          )}</strong></div>
          <div class="stat-cell"><span>限流次数</span><strong>${formatNumber(
            stats.rate_limit_hits
          )}</strong></div>
        </div>

        ${errorHtml}

        <div class="acc-actions">
          <div class="acc-actions-left">
            <button class="btn-subtle btn-xs" data-action="activate" ${
              acc.is_active ? "disabled" : ""
            }>设为当前</button>
            <button class="btn-subtle btn-xs" data-action="refresh">刷新额度</button>
            <button class="btn-subtle btn-xs" data-action="sharing" ${
              state.sharingPending.has(acc.id) ? "disabled" : ""
            }>${state.sharingPending.has(acc.id) ? "请求中…" : "同意数据共享"}</button>
            ${
              acc.status === "cooldown" || acc.status === "blocked"
                ? `<button class="btn-subtle btn-xs" data-action="reset-cooldown">解除冷却</button>`
                : ""
            }
          </div>
          <div class="acc-actions-right">
            <button class="btn-subtle btn-xs" data-action="edit">编辑 / 预算</button>
            <button class="btn-danger-outline btn-xs" data-action="delete">移除</button>
          </div>
        </div>
      </article>
    `;
  }

  // OAuth Login Flow
  function openAddAccountModal() {
    els.newAccountLabel.value = "";
    setFeedback(els.addAccountFeedback, "", "");
    openModal("add-account-modal");
    els.newAccountLabel.focus();
  }

  async function startAddAccount() {
    setFeedback(els.addAccountFeedback, "", "");
    els.confirmAddAccountBtn.disabled = true;
    const label = els.newAccountLabel.value.trim();
    try {
      const res = await fetch("/api/accounts/login", {
        method: "POST",
        headers: authHeaders({ "Content-Type": "application/json" }),
        body: JSON.stringify(label ? { label } : {}),
      });
      const data = await res.json();
      if (!res.ok) {
        setFeedback(
          els.addAccountFeedback,
          data?.error?.message || `启动登录失败 (HTTP ${res.status})`,
          "err"
        );
        return;
      }
      if (data.authorization_url) {
        closeModal("add-account-modal");
        els.oauthPendingBanner.hidden = false;
        els.oauthPendingLink.href = data.authorization_url;
        window.open(data.authorization_url, "_blank", "noopener,noreferrer");
        startLoginPolling();
        showToast("已打开 River 授权页面，请完成登录");
      } else if (data.status === "pending") {
        closeModal("add-account-modal");
        startLoginPolling();
        showToast("已有 River 登录流程进行中，请稍候…");
      }
    } catch (err) {
      setFeedback(els.addAccountFeedback, `请求失败：${err.message}`, "err");
    } finally {
      els.confirmAddAccountBtn.disabled = false;
    }
  }

  function startLoginPolling() {
    if (state.loginPollTimer) return;
    const prevCount = state.pool?.summary?.total || 0;
    state.loginPollTimer = setInterval(async () => {
      const st = await fetchStatus();
      if (!st) return;
      const nowCount = st.pool?.summary?.total || 0;
      if (!st.login_in_progress) {
        stopLoginPolling();
        if (st.login_error) {
          showToast(`授权失败：${st.login_error}`);
        } else if (nowCount >= prevCount) {
          const sharing = st.login_sharing;
          if (sharing && sharing.ok && sharing.enabled) {
            showToast("River 账号授权成功，已同意并开启数据共享");
          } else if (sharing && sharing.ok) {
            showToast(`River 账号授权成功（${sharing.message || "未提供数据共享开关"}）`);
          } else if (sharing) {
            showToast(`账号已加入，但数据共享未开启：${sharing.message || "未知原因"}`);
          } else {
            showToast("River 账号授权成功并已加入账号池");
          }
          fetchModels(true);
        }
      }
    }, 1500);
  }

  function stopLoginPolling() {
    if (state.loginPollTimer) {
      clearInterval(state.loginPollTimer);
      state.loginPollTimer = null;
    }
  }

  // Account Actions
  async function handleAccountAction(accountId, action) {
    if (action === "activate") {
      const res = await fetch(`/api/accounts/${encodeURIComponent(accountId)}/activate`, {
        method: "POST",
        headers: authHeaders(),
      });
      if (res.ok) {
        state.pool = await res.json();
        renderDashboard();
        showToast("已切换当前主账号");
      } else {
        showToast("切换主账号失败");
      }
      return;
    }

    if (action === "refresh") {
      showToast("正在探测账号状态与上游限额…");
      const res = await fetch(`/api/accounts/${encodeURIComponent(accountId)}/refresh`, {
        method: "POST",
        headers: authHeaders(),
      });
      if (res.ok) {
        state.pool = await res.json();
        renderDashboard();
        showToast("账号额度与状态已刷新");
      } else {
        showToast("刷新失败");
      }
      return;
    }

    if (action === "sharing") {
      if (state.sharingPending.has(accountId)) return;
      state.sharingPending.add(accountId);
      renderDashboard();
      showToast("正在请求 River 开启数据共享…");
      try {
        const res = await fetch(`/api/accounts/${encodeURIComponent(accountId)}/sharing`, {
          method: "POST",
          headers: authHeaders(),
        });
        const data = await res.json().catch(() => ({}));
        if (res.ok && data.pool) {
          state.pool = data.pool;
          const sharing = data.sharing || {};
          if (sharing.ok && sharing.enabled) {
            showToast(sharing.message || "数据共享已开启");
          } else if (sharing.ok) {
            showToast(sharing.message || "River 当前未提供数据共享开关");
          } else {
            showToast(`数据共享未开启：${sharing.message || "未知原因"}`);
          }
        } else {
          showToast(`请求失败：${data?.error?.message || `HTTP ${res.status}`}`);
        }
      } catch (err) {
        showToast(`请求失败：${err.message}`);
      } finally {
        state.sharingPending.delete(accountId);
        renderDashboard();
      }
      return;
    }

    if (action === "reset-cooldown") {
      const res = await fetch(`/api/accounts/${encodeURIComponent(accountId)}`, {
        method: "PATCH",
        headers: authHeaders({ "Content-Type": "application/json" }),
        body: JSON.stringify({ reset_cooldown: true }),
      });
      if (res.ok) {
        state.pool = await res.json();
        renderDashboard();
        showToast("已解除冷却状态");
      }
      return;
    }

    if (action === "edit") {
      const acc = state.pool?.accounts?.find((a) => a.id === accountId);
      if (!acc) return;
      els.editAccountId.value = acc.id;
      els.editAccountLabel.value = acc.label || "";
      els.editAccountEnabled.checked = Boolean(acc.enabled);
      els.editBudgetRequests.value = acc.quota?.budget_requests ?? "";
      els.editBudgetTokens.value = acc.quota?.budget_tokens ?? "";
      openModal("edit-account-modal");
      return;
    }

    if (action === "delete") {
      const acc = state.pool?.accounts?.find((a) => a.id === accountId);
      if (!window.confirm(`确定要吊销并移除账号「${acc?.label || accountId}」吗？`)) {
        return;
      }
      const res = await fetch(`/api/accounts/${encodeURIComponent(accountId)}`, {
        method: "DELETE",
        headers: authHeaders(),
      });
      if (res.ok) {
        state.pool = await res.json();
        renderDashboard();
        showToast("账号已移除");
      } else {
        showToast("移除账号失败");
      }
    }
  }

  async function saveEditAccount() {
    const accountId = els.editAccountId.value;
    const reqBudgetRaw = els.editBudgetRequests.value.trim();
    const tokBudgetRaw = els.editBudgetTokens.value.trim();
    const body = {
      label: els.editAccountLabel.value.trim(),
      enabled: els.editAccountEnabled.checked,
      budget_requests: reqBudgetRaw ? parseInt(reqBudgetRaw, 10) : 0,
      budget_tokens: tokBudgetRaw ? parseInt(tokBudgetRaw, 10) : 0,
    };
    els.saveEditAccountBtn.disabled = true;
    try {
      const res = await fetch(`/api/accounts/${encodeURIComponent(accountId)}`, {
        method: "PATCH",
        headers: authHeaders({ "Content-Type": "application/json" }),
        body: JSON.stringify(body),
      });
      if (res.ok) {
        state.pool = await res.json();
        renderDashboard();
        closeModal("edit-account-modal");
        showToast("账号配置已保存");
      } else {
        showToast("保存失败");
      }
    } finally {
      els.saveEditAccountBtn.disabled = false;
    }
  }

  async function refreshAllAccounts() {
    els.refreshAllBtn.disabled = true;
    try {
      const res = await fetch("/api/accounts/refresh-all", {
        method: "POST",
        headers: authHeaders(),
      });
      if (res.ok) {
        state.pool = await res.json();
        renderDashboard();
        showToast("已刷新所有启用账号的状态与额度");
      } else {
        showToast("批量刷新失败");
      }
    } finally {
      els.refreshAllBtn.disabled = false;
    }
  }

  // Models
  async function fetchModels(silent = false) {
    if (state.status?.gateway_key_required && !state.status?.gateway_key_valid) {
      state.models = [];
      renderModelsTable("请先填写本地网关密钥");
      return;
    }
    try {
      const res = await fetch("/v1/models", { headers: authHeaders() });
      const data = await res.json();
      if (!res.ok) {
        const msg = data?.error?.message || `无法加载模型 (HTTP ${res.status})`;
        state.models = [];
        renderModelsTable(msg);
        if (!silent) showToast(msg);
        return;
      }
      state.models = Array.isArray(data.data) ? data.data : [];
      state.models.sort((a, b) => String(a.id).localeCompare(String(b.id)));
      els.navModelsCount.textContent = String(state.models.length);
      renderModelsTable();
      renderIntegrationSnippets();
    } catch (err) {
      renderModelsTable(`加载失败：${err.message}`);
    }
  }

  function renderModelsTable(errorMsg = "") {
    if (errorMsg) {
      els.modelsTbody.innerHTML = `<tr><td colspan="4" class="empty-cell">${escapeHtml(errorMsg)}</td></tr>`;
      return;
    }
    const q = (els.modelsSearch.value || "").trim().toLowerCase();
    const filtered = state.models.filter(
      (m) =>
        !q ||
        String(m.id || "").toLowerCase().includes(q) ||
        String(m.owned_by || "").toLowerCase().includes(q)
    );
    if (filtered.length === 0) {
      els.modelsTbody.innerHTML = `<tr><td colspan="4" class="empty-cell">${
        state.models.length === 0 ? "暂无模型数据（请先添加至少一个可用 River 账号）" : "没有匹配的模型"
      }</td></tr>`;
      return;
    }
    els.modelsTbody.innerHTML = filtered
      .map((m) => {
        const wire = wireForOwner(m.owned_by);
        return `
          <tr>
            <td class="model-id-cell">${escapeHtml(m.id)}</td>
            <td>${escapeHtml(m.owned_by || "river")}</td>
            <td><span class="wire-pill wire-${wire}">${wireLabel(wire)}</span></td>
            <td class="col-right">
              <button class="btn-subtle btn-xs copy-model-btn" data-model="${escapeHtml(m.id)}">复制 ID</button>
            </td>
          </tr>
        `;
      })
      .join("");
  }

  // Integration Snippets
  function renderIntegrationSnippets() {
    const baseUrl = `${window.location.origin}/v1`;
    const model = state.models[0]?.id || "moonshotai/Kimi-K3.1-Pro";
    const keyRequired = Boolean(state.status?.gateway_key_required);
    const keyPlaceholder = keyRequired ? "<YOUR_GATEWAY_API_KEY>" : "local-placeholder";

    els.snippetBaseUrl.textContent = baseUrl;
    els.snippetModelName.textContent = model;
    els.snippetAuthMode.textContent = keyRequired
      ? "已启用 GATEWAY_API_KEY"
      : "未设置 GATEWAY_API_KEY（可填任意占位值）";

    const snippets = {
      python: {
        title: "Python (OpenAI SDK) — 自动多账号路由",
        code: `from openai import OpenAI

client = OpenAI(
    base_url="${baseUrl}",
    api_key="${keyPlaceholder}",
)

stream = client.chat.completions.create(
    model="${model}",
    messages=[{"role": "user", "content": "你好"}],
    stream=True,
)

for chunk in stream:
    delta = chunk.choices[0].delta
    if delta.content:
        print(delta.content, end="", flush=True)`,
      },
      curl: {
        title: "cURL — Chat Completions",
        code: `curl -N ${baseUrl}/chat/completions \\
  -H "Authorization: Bearer ${keyPlaceholder}" \\
  -H "Content-Type: application/json" \\
  -d '{
    "model": "${model}",
    "stream": true,
    "messages": [{"role": "user", "content": "你好"}]
  }'`,
      },
      node: {
        title: "Node.js / TypeScript (OpenAI SDK)",
        code: `import OpenAI from "openai";

const client = new OpenAI({
  baseURL: "${baseUrl}",
  apiKey: "${keyPlaceholder}",
});

const stream = await client.chat.completions.create({
  model: "${model}",
  messages: [{ role: "user", content: "你好" }],
  stream: true,
});

for await (const chunk of stream) {
  const delta = chunk.choices[0]?.delta;
  if (delta?.content) process.stdout.write(delta.content);
}`,
      },
    };

    const current = snippets[state.snippetLang] || snippets.python;
    els.snippetTitle.textContent = current.title;
    els.snippetCode.textContent = current.code;
  }

  // Event Binding
  function bindEvents() {
    els.themeToggle.addEventListener("click", toggleTheme);

    els.navPills.forEach((btn) => {
      btn.addEventListener("click", () => switchView(btn.dataset.view));
    });

    els.addAccountTopBtn.addEventListener("click", openAddAccountModal);
    els.addAccountSecBtn.addEventListener("click", openAddAccountModal);
    els.confirmAddAccountBtn.addEventListener("click", startAddAccount);

    els.refreshAllBtn.addEventListener("click", refreshAllAccounts);

    els.strategySelect.addEventListener("change", async () => {
      const strategy = els.strategySelect.value;
      const res = await fetch("/api/accounts/strategy", {
        method: "POST",
        headers: authHeaders({ "Content-Type": "application/json" }),
        body: JSON.stringify({ strategy }),
      });
      if (res.ok) {
        state.pool = await res.json();
        renderDashboard();
        showToast(
          strategy === "round_robin"
            ? "已切换为：轮询负载均衡"
            : "已切换为：主账号优先 + 自动切换"
        );
      }
    });

    els.accountsGrid.addEventListener("click", (e) => {
      if (e.target.closest("#empty-add-account-btn")) {
        openAddAccountModal();
        return;
      }
      const actionBtn = e.target.closest("[data-action]");
      if (!actionBtn) return;
      const card = actionBtn.closest("[data-acc-id]");
      if (!card) return;
      handleAccountAction(card.dataset.accId, actionBtn.dataset.action);
    });

    els.saveEditAccountBtn.addEventListener("click", saveEditAccount);

    // Gateway Key Modal
    const openKeyModal = () => {
      els.gatewayKeyInput.value = state.gatewayKey;
      setFeedback(els.keyFeedback, "", "");
      openModal("gateway-key-modal");
    };
    els.gatewayKeyBtn.addEventListener("click", openKeyModal);
    els.bannerKeyBtn.addEventListener("click", openKeyModal);

    els.saveGatewayKeyBtn.addEventListener("click", async () => {
      state.gatewayKey = els.gatewayKeyInput.value.trim();
      if (state.gatewayKey) {
        localStorage.setItem(STORAGE_KEYS.gatewayKey, state.gatewayKey);
      } else {
        localStorage.removeItem(STORAGE_KEYS.gatewayKey);
      }
      const st = await fetchStatus();
      if (!st) return;
      if (st.gateway_key_required && !st.gateway_key_valid) {
        setFeedback(els.keyFeedback, "密钥校验失败，请检查与 GATEWAY_API_KEY 是否一致。", "err");
      } else {
        setFeedback(els.keyFeedback, "本地网关密钥校验通过。", "ok");
        fetchModels(true);
        setTimeout(() => closeModal("gateway-key-modal"), 600);
      }
    });

    // Models
    els.modelsReloadBtn.addEventListener("click", () => fetchModels(false));
    els.modelsSearch.addEventListener("input", () => renderModelsTable());
    els.modelsTbody.addEventListener("click", (e) => {
      const btn = e.target.closest(".copy-model-btn");
      if (btn) copyText(btn.dataset.model, "模型 ID 已复制");
    });

    // Snippets
    els.snippetTabs.forEach((tab) => {
      tab.addEventListener("click", () => {
        state.snippetLang = tab.dataset.lang;
        els.snippetTabs.forEach((t) => t.classList.toggle("active", t === tab));
        renderIntegrationSnippets();
      });
    });
    els.copySnippetBtn.addEventListener("click", () => {
      copyText(els.snippetCode.textContent || "", "示例代码已复制");
    });
    document.querySelectorAll(".copy-target-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        const target = $(btn.dataset.target);
        if (target) copyText(target.textContent || "");
      });
    });

    // Generic modal close
    document.querySelectorAll("[data-close]").forEach((btn) => {
      btn.addEventListener("click", () => closeModal(btn.dataset.close));
    });
    document.querySelectorAll(".modal-backdrop").forEach((backdrop) => {
      backdrop.addEventListener("click", (e) => {
        if (e.target === backdrop) backdrop.hidden = true;
      });
    });
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") {
        document.querySelectorAll(".modal-backdrop").forEach((b) => (b.hidden = true));
      }
    });
  }

  async function init() {
    initTheme();
    bindEvents();
    const st = await fetchStatus();
    if (st && st.authenticated && (!st.gateway_key_required || st.gateway_key_valid)) {
      fetchModels(true);
    }
    // Periodic refresh every 10s so cooldown countdowns & live usage stay up-to-date
    state.autoRefreshTimer = setInterval(() => {
      if (document.visibilityState === "visible") {
        fetchStatus();
      }
    }, 10000);
  }

  init();
})();
