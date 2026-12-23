(function () {
  const envSelector = document.getElementById("env-selector");
  const envBanner = document.getElementById("env-banner");
  const apiBaseInput = document.getElementById("api-base");
  const apiKeyInput = document.getElementById("api-key");
  const hmacSecretInput = document.getElementById("hmac-secret");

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
  const webhooksStatus = document.getElementById("webhooks-status");
  const refreshReconBtn = document.getElementById("refresh-recon-btn");
  const reconStatus = document.getElementById("recon-status");
  const refreshReportsBtn = document.getElementById("refresh-reports-btn");
  const reportsStatus = document.getElementById("reports-status");
  const refreshHistoryBtn = document.getElementById("refresh-history-btn");
  const historyStatus = document.getElementById("history-status");
  const historyTbody = document.getElementById("history-tbody");
  const repBtn = document.getElementById("rep-export");
  const repOutput = document.getElementById("rep-output");

  if (window.location.protocol.startsWith("http")) {
    apiBaseInput.value = window.location.origin;
  }

  let lastResponseId = "";
  let lastResponseJson = "";

  function getBaseUrl() {
    return apiBaseInput.value.trim().replace(/\/+$/, "");
  }

  function toHex(buffer) {
    return Array.from(new Uint8Array(buffer))
      .map((b) => b.toString(16).padStart(2, "0"))
      .join("");
  }

  async function computeHmacHeaders(method, path, rawBody) {
    const keyId = apiKeyInput.value.trim();
    const secret = hmacSecretInput.value;
    const timestamp = String(Math.floor(Date.now() / 1000));
    const headers = {
      "Content-Type": "application/json",
    };

    if (!keyId || !secret) {
      return headers;
    }

    const enc = new TextEncoder();
    const bodyHashBuffer = await crypto.subtle.digest("SHA-256", enc.encode(rawBody));
    const bodyHash = toHex(bodyHashBuffer);
    const canonical = `${timestamp}\n${method.toUpperCase()}\n${path}\n${bodyHash}`;

    const cryptoKey = await crypto.subtle.importKey(
      "raw",
      enc.encode(secret),
      { name: "HMAC", hash: "SHA-256" },
      false,
      ["sign"]
    );
    const sigBuffer = await crypto.subtle.sign("HMAC", cryptoKey, enc.encode(canonical));
    headers["X-Rielx-Key"] = keyId;
    headers["X-Rielx-Timestamp"] = timestamp;
    headers["X-Rielx-Signature"] = toHex(sigBuffer);
    return headers;
  }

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

  envSelector.addEventListener("change", () => {
    const label =
      envSelector.value === "sandbox"
        ? "Sandbox (XRPL Testnet)"
        : "Development (XRPL Testnet)";
    envBanner.innerHTML =
      `Entorno activo: <strong>${label}</strong> — Arquitectura <strong>no custodial</strong> (no procesa Mainnet).`;
  });

  prForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    const path = "/v1/payment-requests";
    const url = `${getBaseUrl()}${path}`;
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
      const headers = await computeHmacHeaders("POST", path, rawBody);
      if (idemKey) {
        headers["Idempotency-Key"] = idemKey;
      }

      const response = await fetch(url, {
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
      const response = await fetch(`${getBaseUrl()}${path}`);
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

  refreshWebhooksBtn.addEventListener("click", () => {
    fetchReadOnlySection(
      "/v1/webhook-endpoints",
      webhooksStatus,
      "Estado vacío: sin endpoints de webhook registrados en esta sesión local."
    );
  });

  refreshReconBtn.addEventListener("click", () => {
    fetchReadOnlySection(
      "/v1/reconciliation/discrepancies",
      reconStatus,
      "Estado vacío: 0 discrepancias abiertas en conciliación de solo lectura."
    );
  });

  refreshReportsBtn.addEventListener("click", () => {
    fetchReadOnlySection(
      "/v1/reports",
      reportsStatus,
      "Estado vacío: sin reportes generados en esta sesión local."
    );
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

  function renderHistoryRows(items) {
    historyTbody.innerHTML = "";
    if (!Array.isArray(items) || items.length === 0) {
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 5;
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

      tr.append(tdE2e, tdAsset, tdAmount, tdRef, tdStatus);
      historyTbody.appendChild(tr);
    });
  }

  async function refreshPaymentHistory() {
    historyStatus.textContent = "Consultando GET /v1/payment-requests...";
    const headers = {};
    const keyId = apiKeyInput.value.trim();
    if (keyId) {
      headers["X-Rielx-Key"] = keyId;
    }

    try {
      const response = await fetch(`${getBaseUrl()}/v1/payment-requests`, { headers });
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

  repBtn.addEventListener("click", () => {
    const cat = document.getElementById("rep-category").value;
    const fmt = document.getElementById("rep-format").value;
    repOutput.textContent = `Exportación preparada: ${cat} [${fmt}]`;
  });
})();
