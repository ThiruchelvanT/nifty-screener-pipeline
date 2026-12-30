from contextlib import contextmanager

import pandas as pd
import pytest

from oracle_core.serving import (
    load_ticker_chart_history,
    set_active_data_source,
)


class _FakeConnEngine:
    def __init__(self) -> None:
        self.executed: list[tuple[str, dict]] = []

    @contextmanager
    def begin(self):
        yield self

    @contextmanager
    def connect(self):
        yield self

    def execute(self, stmt, params=None):
        self.executed.append((str(stmt), dict(params or {})))
        return None


def test_set_active_data_source_accepts_valid_vendors():
    engine = _FakeConnEngine()
    set_active_data_source(engine, "fyers")
    assert len(engine.executed) == 1
    sql, params = engine.executed[0]
    assert "UPDATE ops.system_config" in sql
    assert params == {"src": "FYERS"}


def test_set_active_data_source_rejects_unknown_vendor():
    engine = _FakeConnEngine()
    with pytest.raises(ValueError, match="Invalid data source"):
        set_active_data_source(engine, "POLYGON")


def test_load_ticker_chart_history_rejects_invalid_timeframe():
    engine = _FakeConnEngine()
    with pytest.raises(ValueError, match="Unsupported timeframe"):
        load_ticker_chart_history(engine, ticker="TCS.NS", timeframe="5m")  # type: ignore[arg-type]


def test_load_ticker_chart_history_sorts_chronologically(monkeypatch):
    engine = _FakeConnEngine()
    mock_df = pd.DataFrame(
        {
            "candle_ts": pd.to_datetime(
                ["2026-12-30 05:00:00+00:00", "2026-12-30 04:45:00+00:00"]
            ),
            "close": [3950.0, 3940.0],
        }
    )
    monkeypatch.setattr(pd, "read_sql", lambda *args, **kwargs: mock_df)

    out = load_ticker_chart_history(engine, ticker="TCS.NS", timeframe="15m", limit=50)
    assert out["candle_ts"].is_monotonic_increasing
    assert list(out["close"]) == [3940.0, 3950.0]
