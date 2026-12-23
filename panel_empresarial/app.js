(function () {
  const envSelector = document.getElementById("env-selector");
  const envBanner = document.getElementById("env-banner");
  const loginScreen = document.getElementById("login-screen");
  const appShell = document.getElementById("app-shell");
  const loginFeedback = document.getElementById("login-feedback");
  const sidebarUserEmail = document.getElementById("sidebar-user-email");
  const sidebarUserTenant = document.getElementById("sidebar-user-tenant");
  const sidebarUserRole = document.getElementById("sidebar-user-role");
  const apiBaseInput = document.getElementById("api-base");
  const panelLoginForm = document.getElementById("panel-login-form");
  const loginEmailInput = document.getElementById("login-email");
  const loginPasswordInput = document.getElementById("login-password");
  const sessionStatus = document.getElementById("session-status");
  const sessionUserInfo = document.getElementById("session-user-info");
  const sessionEmail = document.getElementById("session-email");
  const sessionTenant = document.getElementById("session-tenant");
  const sessionRole = document.getElementById("session-role");
  const logoutBtn = document.getElementById("logout-btn");
  const sidebarLogoutBtn = document.getElementById("sidebar-logout-btn");

  const prForm = document.getElementById("pr-form");
  const prNetwork = document.getElementById("pr-network");
  const prAsset = document.getElementById("pr-asset");
  const prList = document.getElementById("pr-list");
  const prStatusArea = document.getElementById("pr-status-area");
  const prHttpCode = document.getElementById("pr-http-code");
  const prE2eDisplay = document.getElementById("pr-e2e-display");
  const prResponseJson = document.getElementById("pr-response-json");
  const copyIdBtn = document.getElementById("copy-id-btn");
  const copyJsonBtn = document.getElementById("copy-json-btn");

  const refreshWebhooksBtn = document.getElementById("refresh-webhooks-btn");
  const refreshDeliveriesBtn = document.getElementById("refresh-deliveries-btn");
  const webhookForm = document.getElementById("webhook-form");
  const whUrlInput = document.getElementById("wh-url");
  const whEventSelect = document.getElementById("wh-event");
  const deliveriesList = document.getElementById("deliveries-list");
  const webhookJson = document.getElementById("webhook-json");
  const webhooksStatus = document.getElementById("webhooks-status");
  const refreshReconBtn = document.getElementById("refresh-recon-btn");
  const reconStatus = document.getElementById("recon-status");
  const reconList = document.getElementById("recon-list");
  const refreshReportsBtn = document.getElementById("refresh-reports-btn");
  const reportsStatus = document.getElementById("reports-status");
  const repPeriodSelect = document.getElementById("rep-period");
  const repDateFrom = document.getElementById("rep-date-from");
  const repDateTo = document.getElementById("rep-date-to");
  const dpTrigger = document.getElementById("date-picker-trigger");
  const dpLabel = document.getElementById("date-picker-label");
  const dpPopover = document.getElementById("date-picker-popover");
  const dpMonthTitle = document.getElementById("dp-month-title");
  const dpDays = document.getElementById("dp-days");
  const dpPrev = document.getElementById("dp-prev");
  const dpNext = document.getElementById("dp-next");
  const dpClose = document.getElementById("dp-close");
  const dpApply = document.getElementById("dp-apply");
  const dpHint = document.getElementById("dp-selection-hint");
  const dpPresetBtns = Array.from(document.querySelectorAll(".dp-preset"));
  const repPreviewJson = document.getElementById("rep-preview-json");
  const refreshHistoryBtn = document.getElementById("refresh-history-btn");
  const historyStatus = document.getElementById("history-status");
  const historyTbody = document.getElementById("history-tbody");
  const verifyForm = document.getElementById("verify-form");
  const verifyE2eInput = document.getElementById("verify-e2e");
  const verifyMetaInput = document.getElementById("verify-meta");
  const verifyTxHashInput = document.getElementById("verify-tx-hash");
  const verifyStatusArea = document.getElementById("verify-status-area");
  const verifyHttpCode = document.getElementById("verify-http-code");
  const verifyResultLabel = document.getElementById("verify-result-label");
  const verifyResponseJson = document.getElementById("verify-response-json");
  const vstep1 = document.getElementById("vstep-1");
  const vstep2 = document.getElementById("vstep-2");
  const vstep3 = document.getElementById("vstep-3");
  const repBtn = document.getElementById("rep-export");
  const repOutput = document.getElementById("rep-output");

  if (window.location.protocol.startsWith("http")) {
    apiBaseInput.value = window.location.origin;
  }

  let csrfToken = "";
  let lastResponseId = "";
  let lastResponseJson = "";

  function getBaseUrl() {
    return apiBaseInput.value.trim().replace(/\/+$/, "");
  }

  function applySessionUi(user, nextCsrfToken) {
    if (user) {
      csrfToken = nextCsrfToken || "";
      sessionEmail.textContent = user.email || "";
      sessionTenant.textContent = user.tenant_id || "";
      sessionRole.textContent = user.role || "";
      if (sidebarUserEmail) sidebarUserEmail.textContent = user.email || "";
      if (sidebarUserTenant) sidebarUserTenant.textContent = user.tenant_id || "";
      if (sidebarUserRole) sidebarUserRole.textContent = user.role || "";
      if (verifyE2eInput) verifyE2eInput.value = "";
      if (loginScreen) loginScreen.hidden = true;
      if (appShell) appShell.hidden = false;
      if (loginFeedback) loginFeedback.textContent = "";
      sessionUserInfo.hidden = false;
      sessionStatus.textContent = "Sesión activa (cookie HttpOnly + CSRF en memoria).";
    } else {
      csrfToken = "";
      lastResponseId = "";
      lastResponseJson = "";
      if (sidebarUserEmail) sidebarUserEmail.textContent = "—";
      if (sidebarUserTenant) sidebarUserTenant.textContent = "—";
      if (sidebarUserRole) sidebarUserRole.textContent = "—";
      if (verifyE2eInput) verifyE2eInput.value = "";
      if (verifyMetaInput) verifyMetaInput.value = "";
      if (verifyTxHashInput) verifyTxHashInput.value = "";
      if (loginScreen) loginScreen.hidden = false;
      if (appShell) appShell.hidden = true;
      sessionUserInfo.hidden = true;
      sessionStatus.textContent = "Sesión no iniciada.";
    }
  }

  function panelFetch(path, options = {}) {
    const method = (options.method || "GET").toUpperCase();
    const headers = Object.assign({}, options.headers || {});
    if (method !== "GET" && method !== "HEAD" && csrfToken) {
      headers["X-CSRF-Token"] = csrfToken;
    }
    return fetch(`${getBaseUrl()}${path}`, {
      ...options,
      method,
      headers,
      credentials: "same-origin",
    });
  }

  async function hydrateSession() {
    try {
      const response = await panelFetch("/panel/api/auth/me");
      if (!response.ok) {
        applySessionUi(null, "");
        return;
      }
      const body = await response.json();
      if (body && body.success && body.user) {
        applySessionUi(body.user, body.csrf_token || "");
      } else {
        applySessionUi(null, "");
      }
    } catch {
      applySessionUi(null, "");
    }
  }

  panelLoginForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    if (loginFeedback) loginFeedback.textContent = "Iniciando sesión...";
    try {
      const response = await panelFetch("/panel/api/auth/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          email: loginEmailInput.value.trim(),
          password: loginPasswordInput.value,
        }),
      });
      const body = await response.json();
      if (!response.ok || !body.success) {
        const msg = (body && body.error && body.error.message) || "Credenciales inválidas";
        if (loginFeedback) loginFeedback.textContent = msg;
        sessionStatus.textContent = msg;
        return;
      }
      loginPasswordInput.value = "";
      applySessionUi(body.user, body.csrf_token || "");
    } catch (err) {
      const msg = `No disponible (${err.message || err})`;
      if (loginFeedback) loginFeedback.textContent = msg;
      sessionStatus.textContent = msg;
    }
  });

  async function handleLogout() {
    try {
      await panelFetch("/panel/api/auth/logout", { method: "POST" });
    } finally {
      applySessionUi(null, "");
    }
  }

  if (logoutBtn) logoutBtn.addEventListener("click", handleLogout);
  if (sidebarLogoutBtn) sidebarLogoutBtn.addEventListener("click", handleLogout);

  hydrateSession();

  function futureIsoOneHour() {
    return new Date(Date.now() + 3600 * 1000).toISOString();
  }

  function setHttpBadge(status) {
    prHttpCode.textContent = String(status);
    prHttpCode.className = "badge";
    if (status === 200 || status === 201) {
      prHttpCode.classList.add("badge-active");
    } else if (status === 409 || status === 422) {
      prHttpCode.classList.add("badge-planned");
    } else {
      prHttpCode.classList.add("badge-error");
    }
  }

  const NETWORK_ASSETS = {
    XRPL: [
      { value: "XRP", label: "XRP (ACTIVE)" },
      { value: "RLUSD", label: "RLUSD (ACTIVE)" },
      { value: "USDC", label: "USDC (ACTIVE)" },
    ],
    STELLAR: [
      { value: "XLM", label: "XLM (ACTIVE)" },
      { value: "USDC", label: "USDC (ACTIVE)" },
    ],
    SOLANA: [
      { value: "SOL", label: "SOL (ACTIVE)" },
      { value: "USDC", label: "USDC (ACTIVE)" },
    ],
    ETHEREUM: [
      { value: "ETH", label: "ETH (ACTIVE)" },
      { value: "USDC", label: "USDC (ACTIVE)" },
    ],
  };

  function syncAssetsForNetwork() {
    const assets = NETWORK_ASSETS[prNetwork.value] || NETWORK_ASSETS.XRPL;
    prAsset.innerHTML = "";
    assets.forEach((a) => {
      const opt = document.createElement("option");
      opt.value = a.value;
      opt.textContent = a.label;
      prAsset.appendChild(opt);
    });
  }

  prNetwork.addEventListener("change", syncAssetsForNetwork);

  const navLinks = Array.from(document.querySelectorAll(".sidebar-nav a[data-view]"));
  const quickLinks = Array.from(document.querySelectorAll("[data-nav-view]"));
  const viewSections = Array.from(document.querySelectorAll(".view[data-view]"));
  const VALID_VIEWS = new Set(viewSections.map((el) => el.dataset.view));

  function switchView(viewName, updateHash = true) {
    const target = VALID_VIEWS.has(viewName) ? viewName : "resumen";
    viewSections.forEach((sec) => {
      sec.hidden = sec.dataset.view !== target;
    });
    navLinks.forEach((link) => {
      link.classList.toggle("active", link.dataset.view === target);
    });
    if (updateHash && window.location.hash !== `#${target}`) {
      history.replaceState(null, "", `#${target}`);
    }
  }

  navLinks.forEach((link) => {
    link.addEventListener("click", (e) => {
      e.preventDefault();
      switchView(link.dataset.view);
    });
  });

  quickLinks.forEach((link) => {
    link.addEventListener("click", (e) => {
      e.preventDefault();
      switchView(link.dataset.navView);
    });
  });

  window.addEventListener("hashchange", () => {
    switchView(window.location.hash.replace(/^#/, ""), false);
  });

  switchView(window.location.hash.replace(/^#/, "") || "resumen", false);

  envSelector.addEventListener("change", () => {
    const label =
      envSelector.value === "sandbox"
        ? "Sandbox (Multi-Network Testnet)"
        : "Development (Multi-Network Testnet)";
    envBanner.innerHTML =
      `Entorno activo: <strong>${label}</strong> — Arquitectura <strong>no custodial</strong> (no procesa Mainnet).`;
  });

  prForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    const path = "/panel/api/payment-requests";
    const network = document.getElementById("pr-network").value;
    const asset = document.getElementById("pr-asset").value;
    // Importe preservado estrictamente como string decimal exacto (nunca parseFloat).
    const amount = document.getElementById("pr-amount").value.trim();
    const internalReference = document.getElementById("pr-ref").value.trim();
    const idemKey = document.getElementById("pr-idem").value.trim();

    const payload = {
      network,
      asset,
      amount,
      internal_reference: internalReference,
      expires_at: futureIsoOneHour(),
    };
    const rawBody = JSON.stringify(payload);

    prStatusArea.hidden = false;
    prResponseJson.textContent = "Enviando solicitud...";

    try {
      const headers = { "Content-Type": "application/json" };
      if (idemKey) {
        headers["Idempotency-Key"] = idemKey;
      }

      const response = await panelFetch(path, {
        method: "POST",
        headers,
        body: rawBody,
      });
      const jsonBody = await response.json();
      setHttpBadge(response.status);

      lastResponseJson = JSON.stringify(jsonBody, null, 2);
      prResponseJson.textContent = lastResponseJson;

      if (jsonBody && jsonBody.success && jsonBody.data) {
        const d = jsonBody.data;
        lastResponseId = d.end_to_end_id || d.id || "";
        prE2eDisplay.textContent = ` ${d.end_to_end_id || ""} (${d.status || ""})`;

        const row = document.createElement("div");
        row.className = "row";
        row.innerHTML = `<span class="badge badge-active">${response.status} ${d.status}</span> <span class="mono">${d.end_to_end_id}</span> — ${d.network}:${d.symbol} <span class="mono">${d.amount}</span> (${d.internal_reference})`;
        prList.prepend(row);
        if (response.status === 200 || response.status === 201) {
          refreshPaymentHistory();
        }
      } else {
        const errCode = (jsonBody && jsonBody.error && jsonBody.error.code) || "ERROR";
        lastResponseId = (jsonBody && jsonBody.error && jsonBody.error.request_id) || "";
        prE2eDisplay.textContent = ` ${errCode}`;
      }
    } catch (err) {
      setHttpBadge("ERR");
      lastResponseId = "";
      lastResponseJson = String(err);
      prE2eDisplay.textContent = " Error de red / CORS";
      prResponseJson.textContent = lastResponseJson;
    }
  });

  copyIdBtn.addEventListener("click", async () => {
    if (lastResponseId && navigator.clipboard) {
      await navigator.clipboard.writeText(lastResponseId);
      copyIdBtn.textContent = "ID copiado";
      setTimeout(() => { copyIdBtn.textContent = "Copiar ID"; }, 1200);
    }
  });

  copyJsonBtn.addEventListener("click", async () => {
    if (lastResponseJson && navigator.clipboard) {
      await navigator.clipboard.writeText(lastResponseJson);
      copyJsonBtn.textContent = "JSON copiado";
      setTimeout(() => { copyJsonBtn.textContent = "Copiar JSON"; }, 1200);
    }
  });

  async function fetchReadOnlySection(path, targetEl, emptyLabel) {
    targetEl.textContent = "Consultando...";
    try {
      const response = await panelFetch(path);
      const body = await response.json();
      if (!response.ok) {
        const code = (body && body.error && body.error.code) || `HTTP ${response.status}`;
        targetEl.textContent = `Error: ${code}`;
        return;
      }
      const items = (body && Array.isArray(body.data)) ? body.data : [];
      if (items.length === 0) {
        targetEl.textContent = emptyLabel;
        return;
      }
      targetEl.textContent = `${items.length} registro(s) cargado(s).`;
    } catch (err) {
      targetEl.textContent = `No disponible (${err.message || err})`;
    }
  }

  webhookForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    const url = whUrlInput.value.trim();
    const eventType = whEventSelect.value;
    if (!url) {
      return;
    }
    const path = "/panel/api/webhook-endpoints";
    const rawBody = JSON.stringify({ url, events: [eventType] });
    webhooksStatus.textContent = "Registrando endpoint...";
    try {
      const response = await panelFetch(path, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: rawBody,
      });
      const body = await response.json();
      webhookJson.hidden = false;
      webhookJson.textContent = JSON.stringify(body, null, 2);
      if (response.ok) {
        webhooksStatus.textContent = `Endpoint registrado: ${(body.data && body.data.id) || "OK"}`;
        whUrlInput.value = "";
      } else {
        const code = (body && body.error && body.error.code) || `HTTP ${response.status}`;
        webhooksStatus.textContent = `Error al registrar: ${code} (HTTP ${response.status})`;
      }
    } catch (err) {
      webhooksStatus.textContent = `No disponible (${err.message || err})`;
    }
  });

  refreshWebhooksBtn.addEventListener("click", () => {
    fetchReadOnlySection(
      "/panel/api/webhook-endpoints",
      webhooksStatus,
      "Estado vacío: sin endpoints de webhook registrados en esta sesión local."
    );
  });

  refreshDeliveriesBtn.addEventListener("click", async () => {
    webhooksStatus.textContent = "Consultando entregas...";
    deliveriesList.innerHTML = "";
    try {
      const response = await panelFetch("/panel/api/webhook-deliveries");
      const body = await response.json();
      if (!response.ok) {
        const code = (body && body.error && body.error.code) || `HTTP ${response.status}`;
        webhooksStatus.textContent = `Error: ${code}`;
        return;
      }
      const items = (body && Array.isArray(body.data)) ? body.data : [];
      if (items.length === 0) {
        webhooksStatus.textContent = "Estado vacío: sin entregas de webhook registradas.";
        webhookJson.hidden = true;
        return;
      }
      webhooksStatus.textContent = `${items.length} entrega(s) registrada(s).`;
      items.forEach((d) => {
        const row = document.createElement("div");
        row.className = "row";
        const badgeClass =
          d.status === "DELIVERED" || d.status === "RECORDED_LOCAL"
            ? "badge badge-active"
            : "badge badge-planned";
        const httpLabel = d.http_status != null ? `HTTP ${d.http_status}` : "LOCAL";
        row.innerHTML = `<span class="${badgeClass}">${d.status}</span> <span class="mono">${d.event_id}</span> · ${d.event_type} · ${httpLabel}`;
        deliveriesList.appendChild(row);
      });
      webhookJson.hidden = false;
      webhookJson.textContent = JSON.stringify(items[items.length - 1], null, 2);
    } catch (err) {
      webhooksStatus.textContent = `No disponible (${err.message || err})`;
    }
  });

  refreshReconBtn.addEventListener("click", async () => {
    const path = "/panel/api/reconciliation/discrepancies";
    reconStatus.textContent = "Consultando discrepancias...";
    reconList.innerHTML = "";
    try {
      const response = await panelFetch(path);
      const body = await response.json();
      if (!response.ok) {
        const code = (body && body.error && body.error.code) || `HTTP ${response.status}`;
        reconStatus.textContent = `Error: ${code} (HTTP ${response.status})`;
        return;
      }
      const items = (body && Array.isArray(body.data)) ? body.data : [];
      if (items.length === 0) {
        reconStatus.textContent = "Al día: 0 discrepancias abiertas en conciliación de solo lectura.";
        return;
      }
      reconStatus.textContent = `${items.length} discrepancia(s) detectada(s).`;
      items.forEach((d) => {
        const row = document.createElement("div");
        row.className = "row";
        const st = String(d.status || "OPEN").toUpperCase();
        const badgeCls =
          st === "RESOLVED"
            ? "badge badge-active"
            : st === "REJECTED"
            ? "badge badge-error"
            : "badge badge-planned";
        row.innerHTML = `<span class="${badgeCls}">${st}</span> <span class="mono">${d.type}</span> · ${d.network || ""} <span class="mono">${d.end_to_end_id || ""}</span> (esp: ${d.expected_amount || "—"} / rec: ${d.received_amount || "—"})`;
        reconList.appendChild(row);
      });
    } catch (err) {
      reconStatus.textContent = `No disponible (${err.message || err})`;
    }
  });

  const MONTHS_SHORT = ["ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic"];
  const MONTHS_FULL = [
    "enero", "febrero", "marzo", "abril", "mayo", "junio",
    "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre",
  ];

  function isoDateOffset(daysAgo) {
    const dt = new Date(Date.now() - daysAgo * 86400 * 1000);
    return dt.toISOString().slice(0, 10);
  }

  function formatIsoShort(iso) {
    if (!iso) return "—";
    const [y, m, d] = iso.split("-").map(Number);
    return `${d} ${MONTHS_SHORT[m - 1]} ${y}`;
  }

  let viewDate = new Date();
  let draftPeriod = "month";
  let draftFrom = isoDateOffset(29);
  let draftTo = isoDateOffset(0);
  let pickingStart = true;

  function applyDatesToInputs(period, fromIso, toIso) {
    repPeriodSelect.value = period;
    repDateFrom.value = fromIso;
    repDateTo.value = toIso;
    dpLabel.textContent =
      fromIso === toIso
        ? formatIsoShort(fromIso)
        : `${formatIsoShort(fromIso)} — ${formatIsoShort(toIso)}`;
  }

  function syncPresetButtons() {
    dpPresetBtns.forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.preset === draftPeriod);
    });
  }

  function renderCalendar() {
    const year = viewDate.getUTCFullYear();
    const month = viewDate.getUTCMonth();
    dpMonthTitle.textContent = `${MONTHS_FULL[month]} ${year}`;
    dpDays.innerHTML = "";

    const firstDay = new Date(Date.UTC(year, month, 1));
    const offset = (firstDay.getUTCDay() + 6) % 7; // Lunes = 0
    const daysInMonth = new Date(Date.UTC(year, month + 1, 0)).getUTCDate();

    for (let i = 0; i < offset; i++) {
      const spacer = document.createElement("span");
      dpDays.appendChild(spacer);
    }

    for (let d = 1; d <= daysInMonth; d++) {
      const mm = String(month + 1).padStart(2, "0");
      const dd = String(d).padStart(2, "0");
      const iso = `${year}-${mm}-${dd}`;
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "dp-day";
      btn.textContent = String(d);

      if (draftFrom && iso === draftFrom) btn.classList.add("range-start");
      if (draftTo && iso === draftTo) btn.classList.add("range-end");
      if (draftFrom && draftTo && iso > draftFrom && iso < draftTo) {
        btn.classList.add("in-range");
      }

      btn.addEventListener("click", () => {
        draftPeriod = "custom";
        syncPresetButtons();
        if (pickingStart || !draftFrom) {
          draftFrom = iso;
          draftTo = iso;
          pickingStart = false;
        } else {
          if (iso < draftFrom) {
            draftTo = draftFrom;
            draftFrom = iso;
          } else {
            draftTo = iso;
          }
          pickingStart = true;
        }
        renderCalendar();
      });
      dpDays.appendChild(btn);
    }

    dpHint.textContent =
      draftFrom && draftTo ? `${draftFrom} → ${draftTo}` : "Elige fecha";
  }

  function closePopover() {
    dpPopover.hidden = true;
    dpTrigger.setAttribute("aria-expanded", "false");
  }

  function openPopover() {
    draftPeriod = repPeriodSelect.value || "month";
    draftFrom = repDateFrom.value || isoDateOffset(29);
    draftTo = repDateTo.value || isoDateOffset(0);
    const [y, m] = draftTo.split("-").map(Number);
    viewDate = new Date(Date.UTC(y, m - 1, 1));
    pickingStart = true;
    syncPresetButtons();
    renderCalendar();
    dpPopover.hidden = false;
    dpTrigger.setAttribute("aria-expanded", "true");
  }

  dpTrigger.addEventListener("click", () => {
    if (dpPopover.hidden) openPopover();
    else closePopover();
  });

  dpPresetBtns.forEach((btn) => {
    btn.addEventListener("click", () => {
      const p = btn.dataset.preset;
      draftPeriod = p;
      pickingStart = true;
      if (p === "day") {
        draftFrom = isoDateOffset(0);
        draftTo = isoDateOffset(0);
      } else if (p === "week") {
        draftFrom = isoDateOffset(6);
        draftTo = isoDateOffset(0);
      } else if (p === "month") {
        draftFrom = isoDateOffset(29);
        draftTo = isoDateOffset(0);
      }
      syncPresetButtons();
      renderCalendar();
    });
  });

  dpPrev.addEventListener("click", () => {
    viewDate = new Date(Date.UTC(viewDate.getUTCFullYear(), viewDate.getUTCMonth() - 1, 1));
    renderCalendar();
  });

  dpNext.addEventListener("click", () => {
    viewDate = new Date(Date.UTC(viewDate.getUTCFullYear(), viewDate.getUTCMonth() + 1, 1));
    renderCalendar();
  });

  dpClose.addEventListener("click", closePopover);

  dpApply.addEventListener("click", () => {
    applyDatesToInputs(draftPeriod, draftFrom, draftTo);
    closePopover();
  });

  document.addEventListener("click", (e) => {
    if (!dpPopover.hidden && !dpPopover.contains(e.target) && !dpTrigger.contains(e.target)) {
      closePopover();
    }
  });

  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && !dpPopover.hidden) {
      closePopover();
    }
  });

  // Inicializar con Mes (Últimos 30 días)
  applyDatesToInputs("month", isoDateOffset(29), isoDateOffset(0));

  function buildReportsQuery(formatOverride) {
    const category = document.getElementById("rep-category").value;
    const fmt = (formatOverride || document.getElementById("rep-format").value).toLowerCase();
    const period = repPeriodSelect.value;
    const params = new URLSearchParams({ category, format: fmt === "csv" ? "csv" : "json", period });
    if (period === "custom") {
      if (repDateFrom.value) params.set("date_from", repDateFrom.value);
      if (repDateTo.value) params.set("date_to", repDateTo.value);
    }
    return { params, category, fmt, period };
  }

  refreshReportsBtn.addEventListener("click", async () => {
    const { params, category, fmt, period } = buildReportsQuery();
    reportsStatus.textContent = "Descargando reporte...";
    try {
      const response = await panelFetch(`/panel/api/reports?${params.toString()}`);
      if (!response.ok) {
        const errBody = await response.json();
        const code = (errBody && errBody.error && errBody.error.code) || `HTTP ${response.status}`;
        reportsStatus.textContent = `Error: ${code} (HTTP ${response.status})`;
        return;
      }
      const blob = await response.blob();
      const ext = fmt === "csv" ? "csv" : "json";
      const fileDate = repDateTo.value || isoDateOffset(0);
      const filename = `rielx_${category}_${fileDate}_${period}.${ext}`;
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = filename;
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(url);
      reportsStatus.textContent = `Descargado: ${filename}`;
    } catch (err) {
      reportsStatus.textContent = `No disponible (${err.message || err})`;
    }
  });

  function statusBadgeClass(status) {
    const s = String(status || "").toUpperCase();
    if (s === "VERIFIED" || s === "CONFIRMED" || s === "DELIVERED") {
      return "badge badge-active";
    }
    if (s === "EXPIRED" || s === "FAILED" || s === "CANCELLED") {
      return "badge badge-error";
    }
    return "badge badge-planned";
  }

  function setVerifyStep(step) {
    vstep1.className = "step-item";
    vstep2.className = "step-item";
    vstep3.className = "step-item";
    if (step === 1) {
      vstep1.classList.add("active");
    } else if (step === 2) {
      vstep1.classList.add("done");
      vstep2.classList.add("active");
    } else if (step === 3) {
      vstep1.classList.add("done");
      vstep2.classList.add("done");
      vstep3.classList.add("done");
    }
  }

  function preloadVerifyCard(item) {
    switchView("solicitudes");
    verifyE2eInput.value = item.end_to_end_id || item.id || "";
    verifyMetaInput.value = `${item.network || "—"} / ${item.symbol || item.asset || "—"} · ${item.amount != null ? item.amount : "—"}`;
    verifyTxHashInput.value = "";
    verifyStatusArea.hidden = true;
    setVerifyStep(2);
    document.getElementById("verificar-pago").scrollIntoView({ behavior: "smooth" });
    verifyTxHashInput.focus();
  }

  function renderHistoryRows(items) {
    historyTbody.innerHTML = "";
    if (!Array.isArray(items) || items.length === 0) {
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 6;
      td.className = "empty-cell";
      td.textContent = "No hay solicitudes registradas en la sesión actual.";
      tr.appendChild(td);
      historyTbody.appendChild(tr);
      return;
    }

    items.forEach((item) => {
      const tr = document.createElement("tr");

      const tdE2e = document.createElement("td");
      tdE2e.className = "mono";
      tdE2e.textContent = item.end_to_end_id || item.id || "—";

      const tdAsset = document.createElement("td");
      tdAsset.textContent = `${item.network || "—"} / ${item.symbol || item.asset || "—"}`;

      const tdAmount = document.createElement("td");
      tdAmount.className = "mono";
      tdAmount.textContent = String(item.amount != null ? item.amount : "—");

      const tdRef = document.createElement("td");
      tdRef.textContent = item.internal_reference || "—";

      const tdStatus = document.createElement("td");
      const badge = document.createElement("span");
      badge.className = statusBadgeClass(item.status);
      badge.textContent = item.status || "PENDING";
      tdStatus.appendChild(badge);

      const tdAction = document.createElement("td");
      if (String(item.status || "").toUpperCase() === "PENDING") {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "btn-table";
        btn.textContent = "Verificar";
        btn.addEventListener("click", () => preloadVerifyCard(item));
        tdAction.appendChild(btn);
      } else {
        tdAction.textContent = "—";
      }

      tr.append(tdE2e, tdAsset, tdAmount, tdRef, tdStatus, tdAction);
      historyTbody.appendChild(tr);
    });
  }

  verifyForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    const e2e = verifyE2eInput.value.trim();
    const txHash = verifyTxHashInput.value.trim();
    if (!e2e || !txHash) {
      return;
    }

    const path = `/panel/api/payment-requests/${encodeURIComponent(e2e)}/verify`;
    const rawBody = JSON.stringify({ tx_hash: txHash });
    setVerifyStep(2);
    verifyStatusArea.hidden = false;
    verifyResponseJson.textContent = "Verificando transacción...";

    try {
      const response = await panelFetch(path, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: rawBody,
      });
      const jsonBody = await response.json();

      verifyHttpCode.textContent = String(response.status);
      verifyHttpCode.className = "badge";
      if (response.ok) {
        verifyHttpCode.classList.add("badge-active");
        setVerifyStep(3);
        const st = (jsonBody && jsonBody.data && jsonBody.data.status) || "VERIFIED";
        verifyResultLabel.textContent = ` ${e2e} (${st})`;
        refreshPaymentHistory();
      } else {
        verifyHttpCode.classList.add(response.status === 409 ? "badge-planned" : "badge-error");
        const errCode = (jsonBody && jsonBody.error && jsonBody.error.code) || "ERROR";
        verifyResultLabel.textContent = ` ${errCode}`;
      }
      verifyResponseJson.textContent = JSON.stringify(jsonBody, null, 2);
    } catch (err) {
      verifyHttpCode.textContent = "ERR";
      verifyHttpCode.className = "badge badge-error";
      verifyResultLabel.textContent = " Error de red / CORS";
      verifyResponseJson.textContent = String(err);
    }
  });

  async function refreshPaymentHistory() {
    historyStatus.textContent = "Consultando historial...";
    try {
      const response = await panelFetch("/panel/api/payment-requests");
      const body = await response.json();
      if (!response.ok) {
        const code = (body && body.error && body.error.code) || `HTTP ${response.status}`;
        historyStatus.textContent = `Error al consultar historial: ${code} (HTTP ${response.status})`;
        return;
      }
      const items = (body && Array.isArray(body.data)) ? body.data : [];
      renderHistoryRows(items);
      historyStatus.textContent =
        items.length === 0
          ? "Estado vacío: 0 solicitudes en la sesión actual."
          : `${items.length} solicitud(es) cargada(s).`;
    } catch (err) {
      historyStatus.textContent = `No se pudo conectar al servidor (${err.message || err}).`;
    }
  }

  refreshHistoryBtn.addEventListener("click", refreshPaymentHistory);

  repBtn.addEventListener("click", async () => {
    const { params, category, fmt, period } = buildReportsQuery();
    repOutput.textContent = `Previsualización: ${category} [${fmt.toUpperCase()} / ${period}]`;
    reportsStatus.textContent = "Consultando reporte...";
    try {
      const response = await panelFetch(`/panel/api/reports?${params.toString()}`);
      const text = await response.text();
      repPreviewJson.hidden = false;
      if (!response.ok) {
        repPreviewJson.textContent = text;
        reportsStatus.textContent = `Error HTTP ${response.status}`;
        return;
      }
      if (fmt === "csv") {
        repPreviewJson.textContent = text || "(CSV vacío para el período seleccionado)";
      } else {
        try {
          repPreviewJson.textContent = JSON.stringify(JSON.parse(text), null, 2);
        } catch {
          repPreviewJson.textContent = text;
        }
      }
      reportsStatus.textContent = `Previsualización lista (${period}).`;
    } catch (err) {
      reportsStatus.textContent = `No disponible (${err.message || err})`;
    }
  });
})();
