"""
Unit tests for dynamic data loss threshold handling in docker agent pipeline and writers.
"""

import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest
from unittest.mock import MagicMock, patch
from engine.pipeline.base import PipelineContext
from engine.pipeline.steps import JobCompletionStep


def test_job_completion_step_respects_custom_threshold():
    step = JobCompletionStep()

    # Case 1: 10% failures with 20% allowed threshold -> Should pass
    ctx_pass = PipelineContext(
        backend_url="http://mock-api",
        agent_token="ag_mock_token",
        job_id="job_123",
        plan_ast={},
        source_db_urls={},
        target_db_url="postgresql://mock",
        total_processed=1000,
        total_successful=900,
        total_failed=100,  # 10%
        total_skipped=0,
        max_data_loss_percent=20.0,
    )
    with patch("engine.pipeline.steps._report_progress") as mock_report, \
         patch("engine.pipeline.steps.CheckpointManager.clear_job_checkpoints"):
        step.execute(ctx_pass)
        assert mock_report.called
        args, _ = mock_report.call_args
        assert args[3] == "completed"

    # Case 2: 10% failures with 5% allowed threshold -> Should abort
    ctx_abort = PipelineContext(
        backend_url="http://mock-api",
        agent_token="ag_mock_token",
        job_id="job_456",
        plan_ast={},
        source_db_urls={},
        target_db_url="postgresql://mock",
        total_processed=1000,
        total_successful=900,
        total_failed=100,  # 10%
        total_skipped=0,
        max_data_loss_percent=5.0,  # Lower than 10%
    )
    with pytest.raises(RuntimeError) as exc_info:
        step.execute(ctx_abort)
    assert "aborted at completion check" in str(exc_info.value)
    assert "5.0%" in str(exc_info.value)
    assert "tolerable data loss threshold" in str(exc_info.value)


def test_job_completion_step_zero_loss_strict_threshold():
    step = JobCompletionStep()

    # 1 failure out of 1000 rows with 0.0% threshold -> Should abort
    ctx_strict = PipelineContext(
        backend_url="http://mock-api",
        agent_token="ag_mock_token",
        job_id="job_789",
        plan_ast={},
        source_db_urls={},
        target_db_url="postgresql://mock",
        total_processed=1000,
        total_successful=999,
        total_failed=1,
        total_skipped=0,
        max_data_loss_percent=0.0,
    )
    with pytest.raises(RuntimeError) as exc_info:
        step.execute(ctx_strict)
    assert "aborted at completion check" in str(exc_info.value)
    assert "0.0%" in str(exc_info.value)
    assert "tolerable data loss threshold" in str(exc_info.value)
