(function () {
  const envSelector = document.getElementById("env-selector");
  const envBanner = document.getElementById("env-banner");
  const prForm = document.getElementById("pr-form");
  const prList = document.getElementById("pr-list");
  const repBtn = document.getElementById("rep-export");
  const repOutput = document.getElementById("rep-output");

  envSelector.addEventListener("change", () => {
    const label = envSelector.value === "sandbox" ? "Sandbox (XRPL Testnet)" : "Development (XRPL Testnet)";
    envBanner.innerHTML =
      `Entorno activo: <strong>${label}</strong> — Arquitectura <strong>no custodial</strong> (no procesa Mainnet).`;
  });

  prForm.addEventListener("submit", (e) => {
    e.preventDefault();
    const network = document.getElementById("pr-network").value;
    const asset = document.getElementById("pr-asset").value;
    const amount = document.getElementById("pr-amount").value.trim();
    const ref = document.getElementById("pr-ref").value.trim();
    const e2e = "E2E-" + Math.random().toString(16).slice(2, 14).toUpperCase();

    const row = document.createElement("div");
    row.className = "row";
    row.innerHTML = `<span class="badge badge-active">PENDING</span> <span class="mono">${e2e}</span> — ${network}:${asset} <span class="mono">${amount}</span> (${ref})`;
    prList.prepend(row);
  });

  repBtn.addEventListener("click", () => {
    const cat = document.getElementById("rep-category").value;
    const fmt = document.getElementById("rep-format").value;
    repOutput.textContent = `Exportación preparada: ${cat} [${fmt}]`;
  });
})();
