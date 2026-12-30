"""
Centralized database connection and JDBC configuration factory.
Supports:
  - psycopg2 (GitHub Actions / local scripts / Streamlit)
  - pg8000 + NullPool (AWS Lambda behind Neon PgBouncer pooler)
  - PostgreSQL JDBC config (PySpark EOD engine)
"""

from __future__ import annotations

import os
import ssl
from typing import Literal
from urllib.parse import quote_plus

from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.pool import NullPool

DriverType = Literal["psycopg2", "pg8000"]

# Module-level cache: lets AWS Lambda reuse Engine setup across warm invocations
_ENGINE_CACHE: dict[tuple[DriverType, bool], Engine] = {}


def _get_db_params() -> dict[str, str]:
    host = os.getenv("NEON_HOST", "").strip()
    password = os.getenv("NEON_PASSWORD", "").strip()
    user = os.getenv("NEON_USER", "neondb_owner").strip()
    dbname = os.getenv("NEON_DB", "neondb").strip()
    port = os.getenv("NEON_PORT", "5432").strip()

    if not host or not password:
        raise ValueError(
            "Missing required database environment variables: NEON_HOST and NEON_PASSWORD."
        )

    return {
        "host": host,
        "password": password,
        "user": user,
        "dbname": dbname,
        "port": port,
    }


def build_sqlalchemy_url(driver: DriverType = "psycopg2") -> str:
    """
    Constructs an explicit driver-qualified SQLAlchemy URL.
    Explicit `+psycopg2` / `+pg8000` prevents SQLAlchemy 2.1+ driver-resolution crashes.
    """
    p = _get_db_params()
    safe_user = quote_plus(p["user"])
    safe_pass = quote_plus(p["password"])

    base = f"postgresql+{driver}://{safe_user}:{safe_pass}@{p['host']}:{p['port']}/{p['dbname']}"
    # pg8000 rejects ?sslmode=require in the URL; SSL is passed via connect_args instead
    return f"{base}?sslmode=require" if driver == "psycopg2" else base


def get_engine(
    driver: DriverType = "psycopg2",
    use_null_pool: bool | None = None,
) -> Engine:
    """
    Returns a cached SQLAlchemy Engine.
    Defaults to NullPool for pg8000 (AWS Lambda) so frozen containers never hold
    stale idle sockets against Neon's PgBouncer connection pooler.
    """
    if use_null_pool is None:
        use_null_pool = driver == "pg8000"

    cache_key = (driver, use_null_pool)
    if cache_key in _ENGINE_CACHE:
        return _ENGINE_CACHE[cache_key]

    url = build_sqlalchemy_url(driver=driver)
    kwargs: dict = {}

    if driver == "pg8000":
        kwargs["connect_args"] = {"ssl_context": ssl.create_default_context()}

    if use_null_pool:
        kwargs["poolclass"] = NullPool
    else:
        kwargs["pool_pre_ping"] = True

    engine = create_engine(url, **kwargs)
    _ENGINE_CACHE[cache_key] = engine
    return engine


def get_jdbc_config(fetchsize: int = 10000) -> tuple[str, dict[str, str]]:
    """Returns (jdbc_url, properties) for PySpark JDBC reads/writes."""
    p = _get_db_params()
    jdbc_url = f"jdbc:postgresql://{p['host']}:{p['port']}/{p['dbname']}?sslmode=require"
    properties = {
        "user": p["user"],
        "password": p["password"],
        "driver": "org.postgresql.Driver",
        "fetchsize": str(fetchsize),
    }
    return jdbc_url, properties
