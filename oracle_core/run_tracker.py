"""
Context manager for logging job lifecycle, row counts, and DQ warnings
into ops.pipeline_runs.
"""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Engine

START_RUN_SQL = text("""
    INSERT INTO ops.pipeline_runs (job_name, timeframe)
    VALUES (:job_name, :timeframe)
    RETURNING run_id
""")

FINISH_RUN_SQL = text("""
    UPDATE ops.pipeline_runs
    SET
        finished_at   = NOW(),
        status        = :status,
        rows_read     = :rows_read,
        rows_written  = :rows_written,
        dq_warnings   = CAST(:dq_warnings AS JSONB),
        error_message = :error_message
    WHERE run_id = :run_id
""")


class PipelineRunTracker:
    def __init__(
        self,
        engine: Engine,
        job_name: str,
        timeframe: str | None = None,
    ) -> None:
        self.engine = engine
        self.job_name = job_name
        self.timeframe = timeframe
        self.run_id: int | None = None
        self.rows_read: int = 0
        self.rows_written: int = 0
        self.dq_warnings: list[dict[str, Any]] = []
        self._skipped_reason: str | None = None

    def add_warning(self, warning: dict[str, Any] | None) -> None:
        if warning:
            self.dq_warnings.append(warning)

    def add_warnings(self, warnings: list[dict[str, Any]]) -> None:
        for w in warnings:
            self.add_warning(w)

    def mark_skipped(self, reason: str) -> None:
        self._skipped_reason = reason

    def __enter__(self) -> PipelineRunTracker:
        with self.engine.begin() as conn:
            self.run_id = conn.execute(
                START_RUN_SQL,
                {"job_name": self.job_name, "timeframe": self.timeframe},
            ).scalar_one()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> bool:
        if self.run_id is None:
            return False

        if exc_type is not None:
            status = "FAILED"
            error_message = f"{exc_type.__name__}: {exc_val}"[:2000]
        elif self._skipped_reason is not None:
            status = "SKIPPED"
            error_message = self._skipped_reason[:2000]
        else:
            status = "SUCCESS"
            error_message = None

        try:
            with self.engine.begin() as conn:
                conn.execute(
                    FINISH_RUN_SQL,
                    {
                        "run_id": self.run_id,
                        "status": status,
                        "rows_read": self.rows_read,
                        "rows_written": self.rows_written,
                        "dq_warnings": json.dumps(self.dq_warnings),
                        "error_message": error_message,
                    },
                )
        except Exception as log_err:
            # Never mask the original pipeline exception if audit logging fails
            print(f"⚠️ Failed to finalize ops.pipeline_runs (run_id={self.run_id}): {log_err}")

        # Returning False ensures any original exception still propagates
        return False
