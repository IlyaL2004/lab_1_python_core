"""Контракты очереди и отмены: синхронизация событиями вместо случайных задержек."""

import asyncio
from dataclasses import replace

import pytest

from school_lab.analyzers import LengthAnalyzer
from school_lab.job_executor import JobExecutor
from school_lab.job_models import JobError, JobOptions
from school_lab.job_repository import InMemoryJobRepository
from school_lab.models import Assignment
from school_lab.parsing import parse_submission
from school_lab.reports import AnalysisContext


class ControlledAdapter:
    """Вход: имена сдач со сбоем. Выход: адаптер с барьером release и очередью started."""

    def __init__(self, failures=()):
        self.release = asyncio.Event()
        self.started = asyncio.Queue()
        self.failures = set(failures)
        self.cancelled = []
        self.active = 0
        self.peak = 0

    async def run(self, submission, analyzer_id, context, options):
        self.active += 1
        self.peak = max(self.peak, self.active)
        self.started.put_nowait(submission.submission_id)
        try:
            await self.release.wait()
            if submission.submission_id in self.failures:
                raise RuntimeError("controlled failure")
            return LengthAnalyzer().analyze(submission, context)
        except asyncio.CancelledError:
            self.cancelled.append(submission.submission_id)
            raise
        finally:
            self.active -= 1


@pytest.fixture
def stored_input(raw_submission):
    """Вход: JSON-фикстура. Выход: repository, исходная сдача и её контекст."""
    submission = parse_submission(raw_submission)
    repository = InMemoryJobRepository()
    repository.add_submission(submission)
    context = AnalysisContext(Assignment(submission.assignment_id, "", ()))
    return repository, submission, context


def test_twenty_jobs_respect_limit_three(stored_input):
    repository, submission, context = stored_input

    async def scenario():
        adapter = ControlledAdapter()
        async with JobExecutor(repository, adapter, concurrency_limit=3, queue_limit=20) as executor:
            jobs = [await executor.submit(submission.submission_id, "length", context, f"request-{i}")
                    for i in range(20)]
            for _ in range(3):
                await asyncio.wait_for(adapter.started.get(), 2)
            assert adapter.active == executor.active_count == 3
            assert executor.pending_count == 17
            assert adapter.started.empty()
            adapter.release.set()
            await asyncio.wait_for(executor.join(), 5)
            assert executor.peak_running == adapter.peak == 3
            assert executor.active_count == executor.pending_count == adapter.active == 0
        assert [repository.get_job(job.job_id).status for job in jobs] == ["succeeded"] * 20
        assert all(repository.get_report(job.job_id) is not None for job in jobs)

    asyncio.run(scenario())


def test_full_queue_keeps_submission_and_duplicate_key(stored_input):
    repository, submission, context = stored_input

    async def scenario():
        adapter = ControlledAdapter()
        async with JobExecutor(repository, adapter, concurrency_limit=1, queue_limit=1) as executor:
            first = await executor.submit(submission.submission_id, "length", context, "first")
            await asyncio.wait_for(adapter.started.get(), 2)
            waiting = await executor.submit(submission.submission_id, "length", context, "waiting")
            with pytest.raises(JobError) as error:
                await executor.submit(submission.submission_id, "length", context, "rejected")
            assert error.value.code == "queue_full"
            assert repository.get_job_by_key("rejected") is None
            assert repository.get_submission(submission.submission_id) == submission
            duplicate = await executor.submit(submission.submission_id, "length", context, "first")
            assert duplicate.job_id == first.job_id
            with pytest.raises(JobError) as conflict:
                await executor.submit(submission.submission_id, "template", context, "first")
            assert conflict.value.code == "conflict"
            cancelled = await executor.cancel(waiting.job_id)
            assert cancelled.status == "cancelled" and cancelled.started_at is None
            assert executor.pending_count == 0
            accepted = await executor.submit(submission.submission_id, "length", context, "rejected")
            adapter.release.set()
            await executor.join()
        assert repository.get_job(accepted.job_id).status == "succeeded"
        assert repository.get_report(waiting.job_id) is None

    asyncio.run(scenario())


def test_cancel_before_any_worker_starts(stored_input):
    repository, submission, context = stored_input

    async def scenario():
        adapter = ControlledAdapter()
        async with JobExecutor(repository, adapter) as executor:
            job = await executor.submit(submission.submission_id, "length", context, "cancel-pending")
            cancelled = await executor.cancel(job.job_id)
            await executor.join()
            assert cancelled.status == "cancelled" and cancelled.started_at is None
            assert adapter.started.empty() and adapter.active == 0
            assert await executor.cancel(job.job_id) == cancelled

    asyncio.run(scenario())


@pytest.mark.parametrize("recovery", ["execute", "cancel"])
def test_pending_cancel_write_failure_keeps_job_in_queue(stored_input, monkeypatch, recovery):
    repository, submission, context = stored_input
    original_finish = repository.finish

    def failed_write(*args):
        raise OSError("Cannot save cancellation")

    async def scenario():
        adapter = ControlledAdapter()
        async with JobExecutor(repository, adapter, concurrency_limit=1, queue_limit=1) as executor:
            job = await executor.submit(submission.submission_id, "length", context, "cancel-write-error")
            monkeypatch.setattr(repository, "finish", failed_write)
            with pytest.raises(OSError, match="Cannot save cancellation"):
                await executor.cancel(job.job_id)
            assert repository.get_job(job.job_id).status == "pending"
            assert executor.pending_count == 1 and executor.active_count == 0
            duplicate = await executor.submit(submission.submission_id, "length", context, "cancel-write-error")
            assert duplicate.job_id == job.job_id and executor.pending_count == 1
            assert adapter.started.empty()
            monkeypatch.setattr(repository, "finish", original_finish)
            if recovery == "cancel":
                cancelled = await executor.cancel(job.job_id)
                assert cancelled.status == "cancelled" and cancelled.started_at is None
            else:
                adapter.release.set()
            await asyncio.wait_for(executor.join(), 2)
            assert executor.pending_count == executor.active_count == 0
        final = repository.get_job(job.job_id)
        if recovery == "cancel":
            assert final.status == "cancelled" and repository.get_report(job.job_id) is None
            assert adapter.started.empty()
        else:
            assert final.status == "succeeded" and repository.get_report(job.job_id) is not None
            assert adapter.started.get_nowait() == submission.submission_id
            assert adapter.started.empty()

    asyncio.run(scenario())


def test_running_cancel_reaches_adapter_and_other_jobs_continue(stored_input):
    repository, submission, context = stored_input

    async def scenario():
        adapter = ControlledAdapter()
        async with JobExecutor(repository, adapter, concurrency_limit=1) as executor:
            first = await executor.submit(submission.submission_id, "length", context, "cancel-running")
            second = await executor.submit(submission.submission_id, "length", context, "continue")
            await asyncio.wait_for(adapter.started.get(), 2)
            cancelled = await executor.cancel(first.job_id)
            assert cancelled.status == "cancelled" and cancelled.started_at is not None
            assert adapter.cancelled == [submission.submission_id]
            adapter.release.set()
            await executor.join()
            assert repository.get_job(second.job_id).status == "succeeded"
        assert repository.get_report(first.job_id) is None

    asyncio.run(scenario())


def test_timeout_is_failed_and_cleans_adapter(stored_input):
    repository, submission, context = stored_input

    async def scenario():
        adapter = ControlledAdapter()
        async with JobExecutor(repository, adapter) as executor:
            job = await executor.submit(
                submission.submission_id, "length", context, "timeout", JobOptions(timeout_seconds=0.05),
            )
            await asyncio.wait_for(adapter.started.get(), 2)
            await asyncio.wait_for(executor.join(), 2)
            stored = repository.get_job(job.job_id)
            assert stored.status == "failed" and stored.error_code == "timeout"
            assert stored.started_at is not None and stored.finished_at is not None
            assert adapter.cancelled == [submission.submission_id]
            assert adapter.active == executor.active_count == 0
        assert repository.get_report(job.job_id) is None

    asyncio.run(scenario())


def test_collect_errors_keeps_other_results(stored_input):
    repository, submission, context = stored_input
    failed_submission = replace(submission, submission_id="failure")
    repository.add_submission(failed_submission)

    async def scenario():
        adapter = ControlledAdapter(failures={"failure"})
        adapter.release.set()
        async with JobExecutor(repository, adapter) as executor:
            first = await executor.submit(submission.submission_id, "length", context, "success-1")
            failed = await executor.submit("failure", "length", context, "failure")
            last = await executor.submit(submission.submission_id, "length", context, "success-2")
            await executor.join()
        assert repository.get_job(failed.job_id).error_code == "adapter_error"
        assert repository.get_job(failed.job_id).status == "failed"
        assert repository.get_report(failed.job_id) is None
        assert all(repository.get_job(job.job_id).status == "succeeded" for job in (first, last))
        assert all(repository.get_report(job.job_id) is not None for job in (first, last))

    asyncio.run(scenario())


def test_close_cancels_pending_and_running_jobs(stored_input):
    repository, submission, context = stored_input

    async def scenario():
        adapter = ControlledAdapter()
        async with JobExecutor(repository, adapter, concurrency_limit=2) as executor:
            jobs = [await executor.submit(submission.submission_id, "length", context, f"close-{i}")
                    for i in range(4)]
            for _ in range(2):
                await asyncio.wait_for(adapter.started.get(), 2)
        assert adapter.active == executor.active_count == executor.pending_count == 0
        assert all(repository.get_job(job.job_id).status == "cancelled" for job in jobs)
        await executor.close()
        with pytest.raises(JobError) as error:
            await executor.submit(submission.submission_id, "length", context, "after-close")
        assert error.value.code == "executor_closed"

    asyncio.run(scenario())


def test_context_cancellation_propagates_after_cleanup(stored_input):
    repository, submission, context = stored_input

    async def scenario():
        adapter = ControlledAdapter()
        executor = JobExecutor(repository, adapter)

        async def owner():
            async with executor:
                await executor.submit(submission.submission_id, "length", context, "owner-cancel")
                await executor.join()

        task = asyncio.create_task(owner())
        await asyncio.wait_for(adapter.started.get(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert adapter.active == executor.active_count == executor.pending_count == 0
        assert repository.get_job_by_key("owner-cancel").status == "cancelled"

    asyncio.run(scenario())


@pytest.mark.parametrize("invalid_kind", ["wrong_type", "wrong_analyzer"])
def test_invalid_report_is_not_saved(stored_input, invalid_kind):
    repository, submission, context = stored_input

    class InvalidAdapter:
        async def run(self, *args):
            if invalid_kind == "wrong_type":
                return {"unvalidated": True}
            return replace(LengthAnalyzer().analyze(submission, context), analyzer_id="other")

    async def scenario():
        async with JobExecutor(repository, InvalidAdapter()) as executor:
            job = await executor.submit(submission.submission_id, "length", context, "invalid-report")
            await executor.join()
        assert repository.get_job(job.job_id).status == "failed"
        assert repository.get_job(job.job_id).error_code == "invalid_report"
        assert repository.get_report(job.job_id) is None

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", [OSError("Storage unavailable"), RuntimeError()])
def test_report_save_error_is_recorded_without_ready_status(stored_input, monkeypatch, failure):
    repository, submission, context = stored_input

    def broken_save(*args):
        raise failure

    monkeypatch.setattr(repository, "complete_success", broken_save)

    async def scenario():
        adapter = ControlledAdapter()
        adapter.release.set()
        async with JobExecutor(repository, adapter) as executor:
            job = await executor.submit(submission.submission_id, "length", context, "save-error")
            await executor.join()
        stored = repository.get_job(job.job_id)
        assert stored.status == "failed" and stored.error_code == "persistence_error"
        assert stored.error_message == (str(failure) or type(failure).__name__)
        assert repository.get_report(job.job_id) is None

    asyncio.run(scenario())


@pytest.mark.parametrize("message", ["", "   "])
def test_empty_adapter_error_still_finishes_job(stored_input, message):
    repository, submission, context = stored_input

    class FailedAdapter:
        async def run(self, *args):
            raise RuntimeError(message)

    async def scenario():
        async with JobExecutor(repository, FailedAdapter()) as executor:
            job = await executor.submit(submission.submission_id, "length", context, "empty-error")
            await executor.join()
        stored = repository.get_job(job.job_id)
        assert stored.status == "failed" and stored.error_code == "adapter_error"
        assert stored.error_message == "RuntimeError"
        assert repository.get_report(job.job_id) is None

    asyncio.run(scenario())


@pytest.mark.parametrize("options", [
    {"concurrency_limit": 0}, {"concurrency_limit": True},
    {"queue_limit": -1}, {"queue_limit": 1.5},
])
def test_limits_require_positive_integers(stored_input, options):
    with pytest.raises(ValueError):
        JobExecutor(stored_input[0], **options)


def test_not_started_and_missing_job_are_explicit_errors(stored_input):
    repository, submission, context = stored_input

    async def scenario():
        executor = JobExecutor(repository)
        with pytest.raises(JobError) as error:
            await executor.submit(submission.submission_id, "length", context, "not-started")
        assert error.value.code == "executor_closed"
        with pytest.raises(JobError) as error:
            await executor.cancel("missing")
        assert error.value.code == "not_found"
        await executor.close()

    asyncio.run(scenario())
