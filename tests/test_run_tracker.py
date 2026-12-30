import json
from contextlib import contextmanager

import pytest

from oracle_core.run_tracker import PipelineRunTracker


class _FakeResult:
    def __init__(self, scalar_value=None):
        self._scalar_value = scalar_value

    def scalar_one(self):
        return self._scalar_value


class _FakeEngine:
    def __init__(self, returned_run_id: int = 42):
        self.returned_run_id = returned_run_id
        self.calls: list[tuple[str, dict]] = []

    @contextmanager
    def begin(self):
        yield self

    def execute(self, stmt, params=None):
        sql_str = str(stmt)
        self.calls.append((sql_str, dict(params or {})))
        if "RETURNING run_id" in sql_str:
            return _FakeResult(self.returned_run_id)
        return _FakeResult()


def test_run_tracker_logs_success_and_dq_warnings():
    engine = _FakeEngine(returned_run_id=101)

    with PipelineRunTracker(engine, job_name="bronze_15m", timeframe="15m") as run:
        assert run.run_id == 101
        run.rows_read = 500
        run.rows_written = 498
        run.add_warning({"check": "ohlcv_invariants", "dropped_rows": 2})

    assert len(engine.calls) == 2
    start_sql, start_params = engine.calls[0]
    finish_sql, finish_params = engine.calls[1]

    assert "INSERT INTO ops.pipeline_runs" in start_sql
    assert start_params == {"job_name": "bronze_15m", "timeframe": "15m"}

    assert "UPDATE ops.pipeline_runs" in finish_sql
    assert finish_params["run_id"] == 101
    assert finish_params["status"] == "SUCCESS"
    assert finish_params["rows_read"] == 500
    assert finish_params["rows_written"] == 498
    assert finish_params["error_message"] is None
    assert json.loads(finish_params["dq_warnings"]) == [
        {"check": "ohlcv_invariants", "dropped_rows": 2}
    ]


def test_run_tracker_logs_failure_and_propagates_exception():
    engine = _FakeEngine(returned_run_id=202)

    with pytest.raises(RuntimeError, match="Vendor API 503"):
        with PipelineRunTracker(engine, job_name="sniper_lambda", timeframe="15m") as run:
            run.rows_read = 120
            raise RuntimeError("Vendor API 503")

    _, finish_params = engine.calls[1]
    assert finish_params["run_id"] == 202
    assert finish_params["status"] == "FAILED"
    assert finish_params["rows_read"] == 120
    assert "RuntimeError: Vendor API 503" in finish_params["error_message"]


def test_run_tracker_logs_skipped_status():
    engine = _FakeEngine(returned_run_id=303)

    with PipelineRunTracker(engine, job_name="sniper_lambda", timeframe="15m") as run:
        run.mark_skipped("Market closed (Weekend)")

    _, finish_params = engine.calls[1]
    assert finish_params["status"] == "SKIPPED"
    assert finish_params["error_message"] == "Market closed (Weekend)"
