# RIELX — Checklist Maestro de Consolidación (`main` @ `837984c`)

> Modo Local-First (sin hosting ni Mainnet). Estado basado exclusivamente en archivos y pruebas existentes en el repositorio.
> Criterio de cierre local: flujos completos de Empresas y Personal verificados en Testnet, secretos cifrados en reposo, persistencia consistente tras reinicios y `0 skipped` en PostgreSQL 16.

## Tablero de estado real

| # | Área | Estado | Evidencia principal | Siguiente acción |
| :- | :--- | :--- | :--- | :--- |
| 1 | **API Enterprise V1 (`/v1/*`)** | **HECHO** | `enterprise_v1_api.py`, `dev_server.py`, `tests/test_enterprise_v1.py`, `tests/test_openapi_v1.py` | Validar paginación por cursor y endpoints faltantes de billeteras/reportes |
| 2 | **Autenticación HMAC v2, RBAC y anti-replay (`ReplayCache`)** | **HECHO** | `enterprise_auth.py`, `replay_cache_store.py`, `migrations/007_replay_cache.sql`, `tests/test_p0_2_auth_and_tenant_isolation.py`, `tests/test_p0_6_replay_cache.py` | Mantener en regresión en CI |
| 3 | **Aislamiento multi-tenant estricto** | **HECHO** | `enterprise_v1_store.py`, `phase6_postgres_stores.py`, `dev_server.py`, `tests/test_p0_1_persistence_and_isolation.py`, `tests/test_p0_2_auth_and_tenant_isolation.py` | Extender a contexto `Personal` cuando se cree |
| 4 | **Persistencia PostgreSQL unificada y pool compartido** | **HECHO** | `db_pool.py`, `enterprise_v1_store.py`, `phase6_postgres_stores.py`, `tenant_auth_store.py`, `migrations/001..005`, `tests/test_p0_3_runtime_postgres.py` | Ejecutar tests en vivo contra PG16 local para bajar `6 skipped` a `0` |
| 5 | **Transactional Outbox y Worker durable (`fencing_token` + backoff)** | **HECHO** | `webhook_worker.py`, `phase6_postgres_stores.py`, `tests/test_p0_4_webhook_worker.py` | Resolver `secret_key_version = NULL` al activar `secret_crypto.py` |
| 6 | **Auditoría global `append-only`** | **HECHO** | `migrations/005_outbox_and_global_audit.sql` (trigger `trg_audit_events_append_only`), `tenant_auth_store.py` | Mantener verificación de no fuga de secretos |
| 7 | **Autenticación humana del Panel (`HttpOnly` + `CSRF`) y UI de 6 vistas** | **HECHO** | `panel_auth.py`, `migrations/006_panel_users_and_sessions.sql`, `panel_empresarial/`, `tests/test_p0_5_panel_auth.py`, `tests/test_panel_empresarial.py` | Conectar pantallas de billeteras externas y reportes |
| 8 | **Doble proveedor XRPL Testnet + consenso `Decimal`** | **HECHO** | `xrpl_adapter.py` (`XRPLJsonRpcProvider`, `XRPLMultiProviderAdapter`), `tests/test_pr1_xrpl_multiprovider.py` | Verificar `TX_NOT_FOUND` vs `TX_PENDING` y modo degradado en Testnet real |
| 9 | **Esquema de cifrado en reposo (`008`, expand-only)** | **PARCIAL** | `migrations/008_secret_encryption_metadata.sql`, `tenant_auth_store.py`, `phase6_postgres_stores.py`, `tests/test_pr2_migration_008_and_crypto_schema.py` | Implementar `secret_crypto.py` (AES-256-GCM/KMS), backfill y migración `009` |
| 10 | **Runner de conciliación solo lectura** | **PARCIAL** | `reconciliation_worker.py`, `reconciliation_engine.py`, `tests/test_pr3_reconciliation_runner.py` | Añadir `JOIN` a `payment_verifications` en `list_payment_requests` y paginación por cursor |
| 11 | **Retención y purga (`ReplayCache` + `idempotency_keys` 12m)** | **PARCIAL** | `retention_worker.py`, `replay_cache_store.py`, `tests/test_pr4_retention_and_purge.py` | Probar en PG16 local; habilitar `dry_run=0` solo con política legal de archivado |
| 12 | **Entrypoint WSGI y probes (`/healthz`, `/readyz`)** | **HECHO** | `wsgi.py`, `tests/test_pr5_wsgi_and_health.py` | Exigir `008` y `RIELX_ENCRYPTION_KEY_B64` en `/readyz` al activar `secret_crypto.py`; entrypoint separado para `production` |
| 13 | **CI automatizado con PostgreSQL 16 efímero (`0 skipped`)** | **HECHO** | `.github/workflows/ci.yml` | Confirmar `pytest` y `psycopg-pool` en `requirements.txt` y primera corrida en GitHub Actions |
| 14 | **Billeteras externas (`Wallet Connection Layer` + verificación de propiedad)** | **PENDIENTE** | Sin implementación aún | Definir interfaz común + primer adapter XRPL (Xaman, Crossmark o GemWallet) |
| 15 | **Rielx Personal (contexto aislado, QR, enlaces)** | **PENDIENTE** | Sin implementación aún | Separar `User` / `Organization` / `Account Context` compartiendo el motor financiero |
| 16 | **Billing y monetización (comisión separada)** | **PENDIENTE** | Sin implementación aún | Reglas de comisión por operación elegible, facturas e idempotencia (nunca descontar on-chain) |
| 17 | **Doble proveedor Stellar/Solana/Ethereum + Reportes 13 categorías (`TXT`/`PDF`)** | **PENDIENTE** | `stellar_adapter.py`, `solana_adapter.py`, `ethereum_adapter.py` (1 proveedor HTTP hoy); `dev_server.py` (solo `JSON`/`CSV`) | Arrancar con `stellar_adapter.py` (parseo real Horizon/XDR + redundancia) |

## Orden sugerido (Local-First)

1. **Seguridad (#9):** `secret_crypto.py` (AES-256-GCM/KMS) + backfill + actualización de `webhook_worker.py`.
2. **Conciliación (#10):** `JOIN` a `payment_verifications` en `list_payment_requests` + cursor.
3. **Billeteras externas (#14):** `Wallet Connection Layer` + verificación de propiedad + 1 adapter XRPL en Testnet.
4. **Rielx Personal (#15) y Billing (#16):** aislamiento de contextos, QR/enlaces y cálculo de comisiones separadas.
5. **Expansión (#17):** Stellar, Solana, Ethereum y exportación PDF/TXT de 13 categorías.
6. **Certificación local:** pruebas E2E en Testnet, concurrencia, recuperación tras reinicio y migraciones desde BD limpia.
7. **Etapa final (fuera de local):** dominio, hosting, TLS, backups y autorización de XRPL Mainnet.