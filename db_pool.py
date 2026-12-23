"""Fábrica de pool de conexiones PostgreSQL compartido (psycopg_pool)."""

from __future__ import annotations

from typing import Any

from psycopg.rows import dict_row

STRICT_POOL_ENVS: frozenset[str] = frozenset({"sandbox", "production"})


def validate_pool_requirement(*, env: str, pool: Any | None) -> str:
    """Exige ConnectionPool inyectado en entornos sandbox y production."""
    resolved_env = (env or "development").strip().lower()
    if resolved_env in STRICT_POOL_ENVS and pool is None:
        raise RuntimeError(
            f"ConnectionPool obligatorio en entorno '{resolved_env}'"
        )
    return resolved_env


def create_connection_pool(
    dsn: str,
    *,
    min_size: int = 1,
    max_size: int = 10,
    timeout: float = 5.0,
):
    """Crea un ConnectionPool compartido para los stores PostgreSQL de Rielx."""
    if not isinstance(dsn, str) or not dsn.strip():
        raise ValueError("dsn debe ser una cadena no vacía")
    try:
        from psycopg_pool import ConnectionPool
    except ImportError as exc:
        raise RuntimeError(
            "psycopg-pool no está instalado; instale la dependencia psycopg-pool"
        ) from exc

    return ConnectionPool(
        conninfo=dsn.strip(),
        min_size=min_size,
        max_size=max_size,
        timeout=timeout,
        kwargs={"row_factory": dict_row},
        open=True,
    )
