import pytest

from oracle_core.db import build_sqlalchemy_url, get_jdbc_config


def test_build_sqlalchemy_url_psycopg2_encodes_special_chars(monkeypatch):
    monkeypatch.setenv("NEON_HOST", "db.example.neon.tech")
    monkeypatch.setenv("NEON_PASSWORD", "p@ss/w#rd!")
    monkeypatch.setenv("NEON_USER", "neondb_owner")
    monkeypatch.setenv("NEON_DB", "neondb")
    monkeypatch.setenv("NEON_PORT", "5432")

    url = build_sqlalchemy_url(driver="psycopg2")
    assert url.startswith("postgresql+psycopg2://")
    assert "p%40ss%2Fw%23rd%21" in url
    assert url.endswith("?sslmode=require")


def test_build_sqlalchemy_url_pg8000_omits_sslmode_query_param(monkeypatch):
    monkeypatch.setenv("NEON_HOST", "db.example.neon.tech")
    monkeypatch.setenv("NEON_PASSWORD", "secret123")

    url = build_sqlalchemy_url(driver="pg8000")
    assert url.startswith("postgresql+pg8000://")
    assert "sslmode" not in url


def test_missing_env_vars_raises_value_error(monkeypatch):
    monkeypatch.delenv("NEON_HOST", raising=False)
    monkeypatch.delenv("NEON_PASSWORD", raising=False)

    with pytest.raises(ValueError, match="NEON_HOST"):
        build_sqlalchemy_url()


def test_get_jdbc_config_returns_valid_spark_tuple(monkeypatch):
    monkeypatch.setenv("NEON_HOST", "db.example.neon.tech")
    monkeypatch.setenv("NEON_PASSWORD", "secret123")

    jdbc_url, props = get_jdbc_config(fetchsize=5000)
    assert jdbc_url == "jdbc:postgresql://db.example.neon.tech:5432/neondb?sslmode=require"
    assert props["driver"] == "org.postgresql.Driver"
    assert props["fetchsize"] == "5000"
    assert props["password"] == "secret123"
