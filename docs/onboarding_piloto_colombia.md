# Onboarding Piloto Colombia — Rielx Sandbox (XRPL Testnet)

Objetivo: incorporar hasta **5 empresas piloto** en Colombia sobre el entorno **Sandbox (XRPL Testnet)** sin afectar fondos reales ni mezclar credenciales con Development o Production.

## 1. Principios y Límites de Alcance
- **No custodial:** cada empresa conserva el control de sus cuentas y firmas. Rielx coordina solicitudes, verifica transacciones, notifica y concilia.
- **Red activa:** únicamente **XRPL** (`XRP`, `RLUSD`, `USDC`). Otras redes (`Stellar`, `Ethereum`, `Solana`) permanecen planificadas.
- **Sin facturación electrónica:** Rielx no reemplaza el sistema contable ni emite facturación electrónica.
- **Montos exactos:** enviar importes siempre como `string` decimal (nunca `float`).

## 2. Checklist de Alta por Empresa
1. **Aislamiento de entorno:** verificar `RIELX_ENV=sandbox` y `RIELX_SANDBOX_DATABASE_URL` independiente.
2. **Credenciales API:** emitir `X-Rielx-Key` + secreto HMAC con rol mínimo necesario (`DEVELOPER` / `FINANCE` / `VIEWER`).
3. **Webhooks:** registrar URL HTTPS, configurar secreto independiente y validar firma HMAC-SHA256 + ventana anti-replay.
4. **Rotación de secretos:** probar rotación con `active_secret` y `previous_secret` sin caída de entregas.
5. **Pruebas funcionales en Sandbox:**
   - `POST /v1/payment-requests` con `Idempotency-Key` (validar `201`, replay `200` y conflicto `409`).
   - Verificación de pago en XRPL Testnet y recepción de webhook.
   - Ejecución de conciliación de solo lectura (`run_reconciliation`) y exportación de reporte (`JSON`/`CSV`).
