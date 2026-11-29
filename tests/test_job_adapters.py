"""Реальный spawn-адаптер: результат, ошибка и освобождение зависшего процесса."""

import asyncio
import multiprocessing
from dataclasses import replace

import pytest

from school_lab.job_adapters import ProcessAnalyzerAdapter, analyze_sync
from school_lab.job_executor import JobExecutor
from school_lab.job_models import JobError, JobOptions
from school_lab.job_repository import InMemoryJobRepository
from school_lab.models import Assignment
from school_lab.parsing import parse_submission
from school_lab.reports import AnalysisContext, validate_report


@pytest.fixture
def adapter_input(raw_submission):
    submission = parse_submission(raw_submission)
    return submission, AnalysisContext(Assignment(submission.assignment_id, "", ()))


def test_spawn_returns_original_analysis_contract(adapter_input):
    submission, context = adapter_input

    async def scenario():
        adapter = ProcessAnalyzerAdapter()
        report = await asyncio.wait_for(adapter.run(submission, "length", context, JobOptions()), 10)
        validate_report(report, submission, context)
        original = analyze_sync(submission, "length", context, JobOptions())
        assert report.findings == original.findings
        assert report.analyzer_id == original.analyzer_id == "length"
        assert report.config_hash == original.config_hash
        assert adapter.started.is_set() and adapter.active_count == 0

    asyncio.run(scenario())


def test_spawn_failure_is_observable_and_process_is_closed(adapter_input):
    submission, context = adapter_input

    async def scenario():
        adapter = ProcessAnalyzerAdapter()
        with pytest.raises(RuntimeError, match="RuntimeError"):
            await asyncio.wait_for(
                adapter.run(submission, "length", context, JobOptions(behavior="error")), 10,
            )
        assert adapter.active_count == 0

    asyncio.run(scenario())


@pytest.mark.parametrize("stop", ["cancel", "timeout"])
def test_actual_hanging_process_is_stopped_after_child_started(adapter_input, stop):
    submission, context = adapter_input

    async def scenario():
        adapter = ProcessAnalyzerAdapter()
        task = asyncio.create_task(adapter.run(submission, "length", context, JobOptions(behavior="hang")))
        await asyncio.wait_for(adapter.started.wait(), 10)
        assert adapter.active_count == 1
        child_pids = {process.pid for process in multiprocessing.active_children()}
        assert child_pids
        if stop == "cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(task, 0.01)
        assert task.cancelled()
        assert adapter.active_count == 0
        assert not child_pids.intersection(process.pid for process in multiprocessing.active_children())

    asyncio.run(scenario())


def test_executor_shutdown_owns_and_stops_real_process(adapter_input):
    submission, context = adapter_input
    repository = InMemoryJobRepository()
    repository.add_submission(submission)

    async def scenario():
        adapter = ProcessAnalyzerAdapter()
        async with JobExecutor(repository, adapter) as executor:
            job = await executor.submit(
                submission.submission_id, "length", context, "hang",
                JobOptions(behavior="hang", timeout_seconds=15),
            )
            await asyncio.wait_for(adapter.started.wait(), 10)
            assert repository.get_job(job.job_id).status == "running"
        assert adapter.active_count == executor.active_count == 0
        assert repository.get_job(job.job_id).status == "cancelled"
        assert repository.get_report(job.job_id) is None

    asyncio.run(scenario())


@pytest.mark.parametrize("all_writes_fail", [False, True])
def test_shutdown_stops_real_process_even_when_cancellation_cannot_be_saved(
    adapter_input, monkeypatch, all_writes_fail,
):
    submission, context = adapter_input
    repository = InMemoryJobRepository()
    repository.add_submission(submission)

    async def scenario():
        adapter = ProcessAnalyzerAdapter()
        executor = JobExecutor(repository, adapter, concurrency_limit=1)
        await executor.start()
        running = await executor.submit(
            submission.submission_id, "length", context, "running",
            JobOptions(behavior="hang", timeout_seconds=15),
        )
        await asyncio.wait_for(adapter.started.wait(), 10)
        pending = await executor.submit(submission.submission_id, "length", context, "pending")
        child_pids = {process.pid for process in multiprocessing.active_children()}
        original_finish = repository.finish

        def failed_write(job_id, *args):
            if all_writes_fail or job_id == pending.job_id:
                raise OSError("Cannot save cancellation")
            return original_finish(job_id, *args)

        monkeypatch.setattr(repository, "finish", failed_write)
        with pytest.raises(JobError) as error:
            await asyncio.wait_for(executor.close(), 5)
        assert error.value.code == "executor_error"
        assert adapter.active_count == executor.active_count == executor.pending_count == 0
        assert not child_pids.intersection(process.pid for process in multiprocessing.active_children())
        assert repository.get_report(running.job_id) is None
        if not all_writes_fail:
            assert repository.get_job(running.job_id).status == "cancelled"
        assert repository.get_job(pending.job_id).status == "pending"

    asyncio.run(scenario())


def test_cpu_work_uses_existing_ast_and_repeat_count_preserves_meaning(adapter_input):
    original, context = adapter_input
    submission = replace(original, code="def solve(value):\n    answer = value + 1\n    return answer\n")
    one = analyze_sync(submission, "ast-features", context, JobOptions(cpu_iterations=1))
    repeated = analyze_sync(submission, "ast-features", context, JobOptions(cpu_iterations=4))
    validate_report(repeated, submission, context)
    assert one.findings == repeated.findings
    assert one.config_hash == repeated.config_hash
    assert one.findings[0].score is None
    assert one.findings[0].evidence
    assert not one.review_required


def test_cpu_analysis_does_not_block_event_loop(adapter_input):
    original, context = adapter_input
    submission = replace(original, code="def solve(value):\n    answer = value + 1\n    return answer\n")

    async def scenario():
        adapter = ProcessAnalyzerAdapter()
        task = asyncio.create_task(adapter.run(
            submission, "ast-features", context, JobOptions(cpu_iterations=100_000),
        ))
        await asyncio.wait_for(adapter.started.wait(), 10)
        heartbeat = asyncio.Event()
        asyncio.get_running_loop().call_soon(heartbeat.set)
        await asyncio.wait_for(heartbeat.wait(), 2)
        assert not task.done()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert adapter.active_count == 0

    asyncio.run(scenario())


@pytest.mark.parametrize("source, status", [("def broken(:", "invalid_source"), ("x = 1\n", "unsupported")])
def test_ast_refusal_is_a_valid_report_not_executor_failure(adapter_input, source, status):
    original, context = adapter_input
    report = analyze_sync(replace(original, code=source), "ast-features", context, JobOptions())
    assert report.findings[0].kind == "processing_error"
    assert status in report.findings[0].explanation
    assert report.findings[0].score is None
    assert report.findings[0].evidence == ()
