import os
import re
from decimal import Decimal, InvalidOperation

from dotenv import load_dotenv
from payment_adapter import PaymentAdapter
from payment_models import (
    Asset,
    BalanceRequest,
    DefaultRippleRequest,
    DefaultRippleResult,
    PaymentRequest,
    PaymentResult,
    PaymentVerificationRequest,
    PaymentVerificationResult,
    TrustLineRequest,
    TrustLineResult,
)
from xrpl.clients import JsonRpcClient
from xrpl.core.addresscodec import is_valid_classic_address
from xrpl.models import AccountSet, IssuedCurrency, Payment, TrustSet
from xrpl.models.amounts import IssuedCurrencyAmount
from xrpl.models.requests import AccountInfo, AccountLines, ServerInfo, Tx
from xrpl.models.transactions.account_set import AccountSetAsfFlag
from xrpl.transaction import autofill_and_sign, submit_and_wait
from xrpl.wallet import Wallet


TESTNET_URL = "https://s.altnet.rippletest.net:51234"
_DROPS_PER_XRP = Decimal("1000000")
_PARTIAL_PAYMENT_FLAG = 0x00020000
_TX_HASH = re.compile(r"^[A-Fa-f0-9]{64}$")
XRPL_ALLOWED_ENVS: frozenset[str] = frozenset({"development", "sandbox"})
_XRPL_MAINNET_MARKERS: tuple[str, ...] = (
    "xrplcluster.com",
    "s1.ripple.com",
    "s2.ripple.com",
    "xrpl.ws",
    "xrpl.org",
)
_REAL_DISCREPANCY_STATUSES: frozenset[str] = frozenset(
    {
        "PARTIAL_PAYMENT",
        "AMOUNT_MISMATCH",
        "DESTINATION_MISMATCH",
        "SOURCE_MISMATCH",
        "ASSET_MISMATCH",
        "TX_FAILED",
        "HASH_MISMATCH",
        "NOT_PAYMENT",
        "INVALID_TX_HASH",
    }
)


def _validate_xrpl_env_and_url(*, env: str | None, rpc_url: str) -> tuple[str, str]:
    resolved_env = (
        env if env is not None else os.environ.get("RIELX_ENV", "development")
    ).strip().lower()
    if resolved_env not in XRPL_ALLOWED_ENVS:
        raise ValueError(
            f"XRPLJsonRpcProvider solo está permitido en development/sandbox, no en {resolved_env}"
        )
    norm_url = (rpc_url or "").strip().rstrip("/")
    if not norm_url or not norm_url.startswith(("http://", "https://")):
        raise ValueError("rpc_url de XRPL debe ser una URL HTTP/HTTPS válida")
    lower_url = norm_url.lower()
    if (
        "testnet" not in lower_url
        and "altnet" not in lower_url
        and "devnet" not in lower_url
        and any(marker in lower_url for marker in _XRPL_MAINNET_MARKERS)
    ):
        raise ValueError(
            "XRPL Mainnet no está permitido en development/sandbox; use Testnet"
        )
    return resolved_env, norm_url


def _parse_exact_decimal(value) -> Decimal | None:
    if isinstance(value, (float, bool)):
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    if isinstance(value, str) and value.strip():
        try:
            dec = Decimal(value.strip())
            return dec if dec.is_finite() else None
        except InvalidOperation:
            return None
    return None


class XRPLAdapter(PaymentAdapter):
    """Adapter XRPL restringido al endpoint público de Testnet.

    Para un proceso de Agent B que sólo verifique cobros, instáncialo con
    ``require_signer=False``. En ese modo no se carga ni se necesita una seed.
    """

    def __init__(
        self,
        *,
        require_signer: bool = True,
        signer_account: str = "agent_a",
        client=None,
    ):
        load_dotenv()

        if os.getenv("XRPL_NETWORK") != "testnet":
            raise RuntimeError(
                "Por seguridad, XRPLAdapter sólo puede ejecutarse en Testnet"
            )
        if signer_account not in {"agent_a", "agent_b", "issuer"}:
            raise ValueError(
                "signer_account debe ser 'agent_a', 'agent_b' o 'issuer'"
            )

        self.client = client or JsonRpcClient(TESTNET_URL)
        self.agent_a_address = os.getenv("AGENT_A_ADDRESS")
        self.signer_account = signer_account
        self.signer_address = None
        self.wallet = None

        if require_signer:
            account_name = signer_account.upper()
            seed = os.getenv(f"{account_name}_SEED")
            address = os.getenv(f"{account_name}_ADDRESS")
            if not seed:
                raise RuntimeError(f"{account_name}_SEED no configurada")
            if not address:
                raise RuntimeError(f"{account_name}_ADDRESS no configurada")

            wallet = Wallet.from_seed(seed)
            if wallet.classic_address != address:
                raise RuntimeError(
                    f"La seed de {signer_account} no corresponde a su address"
                )
            self.wallet = wallet
            self.signer_address = address

    def test_connection(self) -> bool:
        response = self.client.request(ServerInfo())
        return response.is_successful()

    def validate_asset(self, asset: Asset) -> None:
        if not isinstance(asset, Asset):
            raise TypeError("asset debe ser una instancia de Asset")
        if asset.is_xrp:
            if asset.issuer is not None:
                raise ValueError("XRP no debe tener issuer")
            return

        try:
            IssuedCurrency(
                currency=asset.ledger_currency,
                issuer=asset.issuer,
            )
        except Exception as exc:
            raise ValueError(f"Activo emitido inválido: {exc}") from exc

    def validate_destination(self, destination: str) -> None:
        if not isinstance(destination, str) or not is_valid_classic_address(
            destination
        ):
            raise ValueError("Destination no es una dirección XRPL válida")

    @staticmethod
    def _transaction_result(result: dict) -> str:
        metadata = result.get("meta") or {}
        return metadata.get("TransactionResult", "unknown")

    @staticmethod
    def _ledger_index(result: dict) -> int | None:
        ledger_index = result.get("ledger_index")
        return int(ledger_index) if ledger_index is not None else None

    def _to_xrpl_amount(self, amount: Decimal, asset: Asset):
        if not isinstance(amount, Decimal) or not amount.is_finite() or amount <= 0:
            raise ValueError("El monto debe ser un Decimal positivo y finito")

        if asset.is_xrp:
            drops = amount * _DROPS_PER_XRP
            if drops != drops.to_integral_value():
                raise ValueError("Los pagos XRP no pueden tener menos de un drop")
            return str(int(drops))

        return IssuedCurrencyAmount(
            currency=asset.ledger_currency,
            issuer=asset.issuer,
            value=format(amount, "f"),
        )

    @staticmethod
    def _matches_line(line: dict, asset: Asset) -> bool:
        return (
            line.get("account") == asset.issuer
            and str(line.get("currency", "")).upper() == asset.ledger_currency
        )

    def _account_lines(self, address: str, asset: Asset) -> list[dict]:
        response = self.client.request(
            AccountLines(
                account=address,
                peer=asset.issuer,
                ledger_index="validated",
            )
        )
        if not response.is_successful():
            raise RuntimeError(f"Error consultando trust lines: {response.result}")
        return response.result.get("lines", [])

    def get_balance(self, request: BalanceRequest) -> Decimal:
        self.validate_asset(request.asset)
        self.validate_destination(request.address)

        if request.asset.is_xrp:
            response = self.client.request(
                AccountInfo(
                    account=request.address,
                    ledger_index="validated",
                )
            )
            if not response.is_successful():
                raise RuntimeError(f"Error consultando saldo: {response.result}")
            balance_drops = int(response.result["account_data"]["Balance"])
            return Decimal(balance_drops) / _DROPS_PER_XRP

        for line in self._account_lines(request.address, request.asset):
            if self._matches_line(line, request.asset):
                return Decimal(line["balance"])
        return Decimal("0")

    def has_trust_line(self, address: str, asset: Asset) -> bool:
        if asset.is_xrp:
            return False
        self.validate_asset(asset)
        self.validate_destination(address)
        for line in self._account_lines(address, asset):
            if self._matches_line(line, asset):
                return Decimal(line.get("limit", "0")) > 0
        return False

    def _require_signer(self) -> None:
        if self.wallet is None or not self.signer_address:
            raise RuntimeError(
                "Este adapter es de sólo lectura; no tiene un signer configurado"
            )

    def _require_issuer_signer(self) -> None:
        self._require_signer()
        if self.signer_account != "issuer":
            raise RuntimeError(
                "DefaultRipple sólo puede configurarse con signer_account='issuer'"
            )

    def open_trust_line(
        self, request: TrustLineRequest, *, confirm: bool
    ) -> TrustLineResult:
        if not confirm:
            raise PermissionError(
                "Abrir una trust line requiere confirm=True explícito"
            )
        if request.asset.is_xrp:
            raise ValueError("XRP no utiliza trust lines")
        self.validate_asset(request.asset)
        self._require_signer()

        limit_amount = self._to_xrpl_amount(request.limit, request.asset)
        trust_set = TrustSet(
            account=self.signer_address,
            limit_amount=limit_amount,
        )
        signed = autofill_and_sign(trust_set, self.client, self.wallet)
        response = submit_and_wait(signed, self.client)
        result = response.result
        transaction_result = self._transaction_result(result)
        return TrustLineResult(
            success=transaction_result == "tesSUCCESS",
            asset=request.asset,
            limit=request.limit,
            tx_hash=result["hash"],
            ledger_index=self._ledger_index(result),
            transaction_result=transaction_result,
        )

    def configure_default_ripple(
        self, request: DefaultRippleRequest, *, confirm: bool
    ) -> DefaultRippleResult:
        if not isinstance(request, DefaultRippleRequest):
            raise TypeError("request debe ser una instancia de DefaultRippleRequest")
        if not confirm:
            raise PermissionError(
                "Configurar DefaultRipple requiere confirm=True explícito"
            )
        self._require_issuer_signer()

        flag = AccountSetAsfFlag.ASF_DEFAULT_RIPPLE
        account_set = AccountSet(
            account=self.signer_address,
            set_flag=flag if request.enabled else None,
            clear_flag=None if request.enabled else flag,
        )
        signed = autofill_and_sign(account_set, self.client, self.wallet)
        response = submit_and_wait(signed, self.client)
        result = response.result
        transaction_result = self._transaction_result(result)
        return DefaultRippleResult(
            success=transaction_result == "tesSUCCESS",
            enabled=request.enabled,
            tx_hash=result["hash"],
            ledger_index=self._ledger_index(result),
            transaction_result=transaction_result,
        )

    def pay(self, request: PaymentRequest, *, confirm: bool) -> PaymentResult:
        if not confirm:
            raise PermissionError("Enviar un pago requiere confirm=True explícito")
        self.validate_asset(request.asset)
        self.validate_destination(request.destination)
        self._require_signer()

        payment = Payment(
            account=self.signer_address,
            destination=request.destination,
            amount=self._to_xrpl_amount(request.amount, request.asset),
        )
        signed = autofill_and_sign(payment, self.client, self.wallet)
        response = submit_and_wait(signed, self.client)
        result = response.result
        transaction_result = self._transaction_result(result)
        delivered_amount = self._decimal_from_amount(
            (result.get("meta") or {}).get("delivered_amount"), request.asset
        )
        return PaymentResult(
            success=transaction_result == "tesSUCCESS",
            amount=request.amount,
            asset=request.asset,
            destination=request.destination,
            tx_hash=result["hash"],
            ledger_index=self._ledger_index(result),
            delivered_amount=delivered_amount,
            transaction_result=transaction_result,
        )

    def _amount_matches(
        self, value, asset: Asset, expected: Decimal
    ) -> bool:
        try:
            if asset.is_xrp:
                return isinstance(value, str) and Decimal(value) == (
                    expected * _DROPS_PER_XRP
                )
            return (
                isinstance(value, dict)
                and str(value.get("currency", "")).upper()
                == asset.ledger_currency
                and value.get("issuer") == asset.issuer
                and Decimal(value["value"]) == expected
            )
        except (InvalidOperation, KeyError):
            return False

    def _decimal_from_amount(self, value, asset: Asset) -> Decimal | None:
        if value in (None, "unavailable"):
            return None
        try:
            if asset.is_xrp and isinstance(value, str):
                return Decimal(value) / _DROPS_PER_XRP
            if (
                isinstance(value, dict)
                and str(value.get("currency", "")).upper()
                == asset.ledger_currency
                and value.get("issuer") == asset.issuer
            ):
                return Decimal(value["value"])
        except (InvalidOperation, KeyError):
            return None
        return None

    def verify_payment(
        self, request: PaymentVerificationRequest
    ) -> PaymentVerificationResult:
        if not _TX_HASH.fullmatch(request.tx_hash):
            return PaymentVerificationResult(
                verified=False,
                tx_hash=request.tx_hash,
                transaction_result=None,
                ledger_index=None,
                delivered_amount=None,
                reason="El hash de transacción no tiene el formato XRPL esperado",
            )

        try:
            response = self.client.request(Tx(transaction=request.tx_hash))
        except Exception:
            return PaymentVerificationResult(
                verified=False,
                tx_hash=request.tx_hash,
                transaction_result=None,
                ledger_index=None,
                delivered_amount=None,
                reason="No fue posible consultar la transacción en XRPL Testnet",
            )

        result = response.result
        transaction_result = self._transaction_result(result)
        ledger_index = self._ledger_index(result)
        delivered_amount = self._decimal_from_amount(
            (result.get("meta") or {}).get("delivered_amount"), request.asset
        )

        def rejected(reason: str) -> PaymentVerificationResult:
            return PaymentVerificationResult(
                verified=False,
                tx_hash=request.tx_hash,
                transaction_result=transaction_result,
                ledger_index=ledger_index,
                delivered_amount=delivered_amount,
                reason=reason,
            )

        if not response.is_successful():
            return rejected("XRPL no encontró una transacción verificable")
        if result.get("validated") is not True:
            return rejected("La transacción aún no está validada")
        if result.get("hash", request.tx_hash).upper() != request.tx_hash.upper():
            return rejected("El hash devuelto no coincide con el pago solicitado")
        tx_json = result.get("tx_json") or {}
        if tx_json.get("TransactionType") != "Payment":
            return rejected("La transacción no es un Payment")
        if transaction_result != "tesSUCCESS":
            return rejected(f"El pago no fue exitoso: {transaction_result}")
        if int(tx_json.get("Flags", 0)) & _PARTIAL_PAYMENT_FLAG:
            return rejected("No se aceptan pagos parciales")
        if tx_json.get("Destination") != request.destination:
            return rejected("El destino no coincide con el pago esperado")
        if request.source is not None and tx_json.get("Account") != request.source:
            return rejected("El origen no coincide con el pagador esperado")
        payment_amount = tx_json.get("Amount", tx_json.get("DeliverMax"))
        if not self._amount_matches(payment_amount, request.asset, request.amount):
            return rejected("El importe o activo no coincide con el pago esperado")
        if delivered_amount != request.amount:
            return rejected("El ledger no confirmó la entrega exacta esperada")

        return PaymentVerificationResult(
            verified=True,
            tx_hash=request.tx_hash,
            transaction_result=transaction_result,
            ledger_index=ledger_index,
            delivered_amount=delivered_amount,
        )


class XRPLJsonRpcProvider:
    """Proveedor XRPL JSON-RPC de solo lectura para verificación multi-proveedor."""

    def __init__(
        self,
        *,
        provider_name: str,
        rpc_url: str = TESTNET_URL,
        env: str | None = None,
        client=None,
        tx_fetcher=None,
        issuers: dict[str, str | None] | None = None,
    ) -> None:
        resolved_env, norm_url = _validate_xrpl_env_and_url(env=env, rpc_url=rpc_url)
        if not provider_name or not provider_name.strip():
            raise ValueError("provider_name es obligatorio")
        self.provider_name = provider_name.strip()
        self.env = resolved_env
        self.rpc_url = norm_url
        self._client = client
        self._tx_fetcher = tx_fetcher
        self._issuers = dict(issuers) if issuers is not None else {}

    def _resolve_asset(self, asset_id: str) -> tuple[Asset, int]:
        from asset_catalog import get_asset_spec

        mapping = {
            "xrpl:XRP:native": "XRP",
            "xrpl:RLUSD:issuer": "RLUSD",
            "xrpl:USDC:issuer": "USDC",
        }
        symbol = mapping.get(asset_id)
        if symbol is None:
            raise ValueError(f"asset_id no soportado en XRPL: {asset_id}")
        spec = get_asset_spec("XRPL", symbol, require_active=True)
        if symbol == "XRP":
            return Asset("XRP"), spec.decimals
        issuer = self._issuers.get(symbol) or os.environ.get(f"XRPL_{symbol}_ISSUER")
        if not issuer:
            raise ValueError(f"Issuer XRPL no configurado para {symbol}")
        return Asset(symbol, issuer=issuer), spec.decimals

    @staticmethod
    def _extract_decimal(value, asset: Asset) -> Decimal | None:
        if value in (None, "unavailable"):
            return None
        try:
            if asset.is_xrp and isinstance(value, str):
                return Decimal(value) / _DROPS_PER_XRP
            if (
                isinstance(value, dict)
                and str(value.get("currency", "")).upper() == asset.ledger_currency
                and value.get("issuer") == asset.issuer
            ):
                return _parse_exact_decimal(value.get("value"))
        except (InvalidOperation, KeyError):
            return None
        return None

    @staticmethod
    def _amount_matches(value, asset: Asset, expected: Decimal) -> bool:
        try:
            if asset.is_xrp:
                return isinstance(value, str) and Decimal(value) == (
                    expected * _DROPS_PER_XRP
                )
            return (
                isinstance(value, dict)
                and str(value.get("currency", "")).upper() == asset.ledger_currency
                and value.get("issuer") == asset.issuer
                and _parse_exact_decimal(value.get("value")) == expected
            )
        except (InvalidOperation, KeyError):
            return False

    def _fetch_tx(self, tx_hash: str) -> dict | None:
        if self._tx_fetcher is not None:
            return self._tx_fetcher(tx_hash)
        client = self._client or JsonRpcClient(self.rpc_url)
        response = client.request(Tx(transaction=tx_hash))
        if not response.is_successful():
            return None
        return response.result

    def check_tx(
        self,
        tx_hash: str,
        *,
        expected_destination: str,
        expected_amount: str,
        asset_id: str,
        expected_source: str | None = None,
    ):
        from blockchain_adapter_contract import ProviderVerification

        def fail(status: str, *, delivered: str | None = None, ledger: int | None = None):
            return ProviderVerification(
                provider_name=self.provider_name,
                verified=False,
                tx_hash=tx_hash,
                delivered_amount=delivered,
                ledger_index=ledger,
                raw_status=status,
            )

        if not isinstance(tx_hash, str) or not _TX_HASH.fullmatch(tx_hash.strip()):
            return fail("INVALID_TX_HASH")
        norm_hash = tx_hash.strip()

        expected_dec = _parse_exact_decimal(expected_amount)
        if expected_dec is None or expected_dec <= 0:
            raise ValueError("expected_amount debe ser Decimal o string decimal positivo")

        asset, max_decimals = self._resolve_asset(asset_id)
        exp = expected_dec.as_tuple().exponent
        if isinstance(exp, int) and exp < -max_decimals:
            raise ValueError(f"Precisión excede {max_decimals} decimales para {asset.currency}")

        try:
            result = self._fetch_tx(norm_hash)
        except Exception:
            return fail("PROVIDER_UNAVAILABLE")

        if result is None:
            return fail("NOT_FOUND")

        ledger_raw = result.get("ledger_index")
        ledger_index = int(ledger_raw) if ledger_raw is not None else None
        meta = result.get("meta") or {}
        tx_result = meta.get("TransactionResult", "unknown")
        delivered_dec = self._extract_decimal(meta.get("delivered_amount"), asset)
        delivered_str = str(delivered_dec) if delivered_dec is not None else None

        if result.get("validated") is not True:
            return fail("PENDING", delivered=delivered_str, ledger=ledger_index)
        if result.get("hash", norm_hash).upper() != norm_hash.upper():
            return fail("HASH_MISMATCH", delivered=delivered_str, ledger=ledger_index)

        tx_json = result.get("tx_json") or {}
        if tx_json.get("TransactionType") != "Payment":
            return fail("NOT_PAYMENT", delivered=delivered_str, ledger=ledger_index)
        if tx_result != "tesSUCCESS":
            return fail("TX_FAILED", delivered=delivered_str, ledger=ledger_index)
        if int(tx_json.get("Flags", 0)) & _PARTIAL_PAYMENT_FLAG:
            return fail("PARTIAL_PAYMENT", delivered=delivered_str, ledger=ledger_index)
        if tx_json.get("Destination") != expected_destination:
            return fail("DESTINATION_MISMATCH", delivered=delivered_str, ledger=ledger_index)
        if expected_source is not None and tx_json.get("Account") != expected_source:
            return fail("SOURCE_MISMATCH", delivered=delivered_str, ledger=ledger_index)

        payment_amount = tx_json.get("Amount", tx_json.get("DeliverMax"))
        if not self._amount_matches(payment_amount, asset, expected_dec):
            return fail("ASSET_MISMATCH", delivered=delivered_str, ledger=ledger_index)
        if delivered_dec is None or delivered_dec != expected_dec:
            return fail("AMOUNT_MISMATCH", delivered=delivered_str, ledger=ledger_index)

        return ProviderVerification(
            provider_name=self.provider_name,
            verified=True,
            tx_hash=norm_hash,
            delivered_amount=str(delivered_dec),
            ledger_index=ledger_index,
            raw_status="SUCCESS",
        )


class XRPLMultiProviderAdapter:
    """Adaptador XRPL multi-proveedor alineado con BlockchainAdapterProtocol."""

    network = "XRPL"

    def __init__(self, primary_provider, secondary_provider=None) -> None:
        self._primary = primary_provider
        self._secondary = secondary_provider

    @staticmethod
    def _safe_check(
        provider,
        tx_hash: str,
        *,
        expected_destination: str,
        expected_amount: str,
        asset_id: str,
        expected_source: str | None,
    ):
        from blockchain_adapter_contract import ProviderVerification

        provider_name = getattr(provider, "provider_name", "unknown-xrpl-provider")
        try:
            return provider.check_tx(
                tx_hash,
                expected_destination=expected_destination,
                expected_amount=expected_amount,
                asset_id=asset_id,
                expected_source=expected_source,
            )
        except Exception:
            return ProviderVerification(
                provider_name=provider_name,
                verified=False,
                tx_hash=tx_hash,
                raw_status="PROVIDER_UNAVAILABLE",
            )

    def verify_transaction(
        self,
        tx_hash: str,
        *,
        expected_destination: str,
        expected_amount: str,
        asset_id: str,
        expected_source: str | None = None,
        metadata: dict | None = None,
    ):
        from blockchain_adapter_contract import MultiProviderVerificationResult

        p1 = self._safe_check(
            self._primary,
            tx_hash,
            expected_destination=expected_destination,
            expected_amount=expected_amount,
            asset_id=asset_id,
            expected_source=expected_source,
        )
        results = [p1]

        if self._secondary is None:
            return MultiProviderVerificationResult(
                verified=False,
                tx_hash=tx_hash,
                network=self.network,
                asset_id=asset_id,
                discrepancy_detected=True,
                discrepancy_reason="SINGLE_PROVIDER_ONLY",
                provider_results=tuple(results),
            )

        p2 = self._safe_check(
            self._secondary,
            tx_hash,
            expected_destination=expected_destination,
            expected_amount=expected_amount,
            asset_id=asset_id,
            expected_source=expected_source,
        )
        results.append(p2)

        # Consenso estricto: ambos verificados, mismo hash y mismo Decimal exacto.
        if p1.verified and p2.verified:
            d1 = _parse_exact_decimal(p1.delivered_amount)
            d2 = _parse_exact_decimal(p2.delivered_amount)
            same_hash = p1.tx_hash.upper() == p2.tx_hash.upper() == tx_hash.upper()
            if same_hash and d1 is not None and d2 is not None and d1 == d2:
                return MultiProviderVerificationResult(
                    verified=True,
                    tx_hash=tx_hash,
                    network=self.network,
                    asset_id=asset_id,
                    discrepancy_detected=False,
                    provider_results=tuple(results),
                )
            return MultiProviderVerificationResult(
                verified=False,
                tx_hash=tx_hash,
                network=self.network,
                asset_id=asset_id,
                discrepancy_detected=True,
                discrepancy_reason="PROVIDER_DISCREPANCY",
                provider_results=tuple(results),
            )

        statuses = {p1.raw_status or "UNKNOWN", p2.raw_status or "UNKNOWN"}
        real_discrepancies = statuses & _REAL_DISCREPANCY_STATUSES
        if real_discrepancies:
            if len(real_discrepancies) == 1 and p1.raw_status == p2.raw_status:
                reason = next(iter(real_discrepancies))
            else:
                reason = "PROVIDER_DISCREPANCY"
            return MultiProviderVerificationResult(
                verified=False,
                tx_hash=tx_hash,
                network=self.network,
                asset_id=asset_id,
                discrepancy_detected=True,
                discrepancy_reason=reason,
                provider_results=tuple(results),
            )

        # Lag de replicación / timeout transitorio -> PENDING_VERIFICATION (sin discrepancia falsa).
        if "PENDING" in statuses or "TX_PENDING" in statuses:
            return MultiProviderVerificationResult(
                verified=False,
                tx_hash=tx_hash,
                network=self.network,
                asset_id=asset_id,
                discrepancy_detected=False,
                discrepancy_reason="TX_PENDING",
                provider_results=tuple(results),
            )

        if "PROVIDER_UNAVAILABLE" in statuses:
            return MultiProviderVerificationResult(
                verified=False,
                tx_hash=tx_hash,
                network=self.network,
                asset_id=asset_id,
                discrepancy_detected=False,
                discrepancy_reason="PROVIDER_UNAVAILABLE",
                provider_results=tuple(results),
            )

        if statuses == {"NOT_FOUND"}:
            return MultiProviderVerificationResult(
                verified=False,
                tx_hash=tx_hash,
                network=self.network,
                asset_id=asset_id,
                discrepancy_detected=True,
                discrepancy_reason="TX_NOT_FOUND",
                provider_results=tuple(results),
            )

        return MultiProviderVerificationResult(
            verified=False,
            tx_hash=tx_hash,
            network=self.network,
            asset_id=asset_id,
            discrepancy_detected=True,
            discrepancy_reason="PROVIDER_DISCREPANCY",
            provider_results=tuple(results),
        )


def build_xrpl_multiprovider_from_env(
    *, env: str | None = None
) -> XRPLMultiProviderAdapter | None:
    """Construye XRPLMultiProviderAdapter desde variables de entorno (Local-First)."""
    primary_url = os.environ.get("RIELX_XRPL_RPC_PRIMARY_URL", "").strip()
    secondary_url = os.environ.get("RIELX_XRPL_RPC_SECONDARY_URL", "").strip()
    if not primary_url:
        return None
    primary = XRPLJsonRpcProvider(
        provider_name="xrpl-rpc-primary",
        rpc_url=primary_url,
        env=env,
    )
    secondary = (
        XRPLJsonRpcProvider(
            provider_name="xrpl-rpc-secondary",
            rpc_url=secondary_url,
            env=env,
        )
        if secondary_url
        else None
    )
    return XRPLMultiProviderAdapter(primary_provider=primary, secondary_provider=secondary)


if __name__ == "__main__":
    print("Conexión XRPL Testnet OK" if XRPLAdapter().test_connection() else "Error")
