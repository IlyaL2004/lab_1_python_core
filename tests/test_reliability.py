"""Конечные повторы, управляемый backoff, отмена и безопасные ошибки."""

import asyncio
import json
import multiprocessing
from dataclasses import replace

import pytest

from school_lab.analyzers import LengthAnalyzer
from school_lab.errors import AnalysisFailure, SubmissionError
from school_lab.job_models import JobError, JobOptions
from school_lab.models import Assignment
from school_lab.parsing import parse_submission
from school_lab.reliability import ReliableExecutor, RetryPolicy, classify_failure
from school_lab.reliability_adapter import ReliableProcessAdapter, RemoteAnalysisError
from school_lab.reliability_repository import ReliableRepository
from school_lab.reports import AnalysisContext


class SequenceAdapter:
    """Вход: последовательность ошибок/None. Выход: контролируемый async-анализатор."""

    def __init__(self, outcomes=()):
        self.outcomes = list(outcomes)
        self.calls = 0

    async def run(self, submission, analyzer_id, context, options):
        """Вход: прежний контракт. Выход: исходный отчёт либо очередная ошибка."""
        index = self.calls
        self.calls += 1
        error = self.outcomes[index] if index < len(self.outcomes) else None
        if error is not None:
            raise error
        return LengthAnalyzer().analyze(submission, context)


@pytest.fixture
def reliable_input(temp_dir, raw_submission):
    """Вход: временный каталог и сдача. Выход: путь SQLite, сдача и контекст."""
    submission = parse_submission(raw_submission)
    context = AnalysisContext(Assignment(submission.assignment_id, "", ()))
    return temp_dir / "reliable.sqlite3", submission, context


@pytest.mark.parametrize("changes", [
    {"max_attempts": 0}, {"max_attempts": True}, {"max_attempts": 1.5},
    {"base_delay_seconds": -1}, {"base_delay_seconds": True},
    {"max_delay_seconds": float("inf")}, {"jitter_seconds": float("nan")},
    {"jitter_seconds": 10 ** 400}, {"base_delay_seconds": 2, "max_delay_seconds": 1},
])
def test_retry_policy_rejects_invalid_values(changes):
    with pytest.raises(ValueError):
        RetryPolicy(**changes)


def test_exponential_backoff_and_jitter_are_capped():
    policy = RetryPolicy(base_delay_seconds=0.1, max_delay_seconds=0.5, jitter_seconds=0.02)
    assert [policy.delay(i, 0.5) for i in range(1, 5)] == pytest.approx([0.11, 0.21, 0.41, 0.5])
    assert policy.delay(1_000_000, 1) == 0.5


@pytest.mark.parametrize("error, code, transient", [
    (ConnectionError("PRIVATE-TOKEN"), "dependency_unavailable", True),
    (TimeoutError("PRIVATE-TOKEN"), "timeout", True),
    (SyntaxError("PRIVATE-TOKEN"), "invalid_source", False),
    (SubmissionError("schema_error", "code", "PRIVATE-TOKEN"), "invalid_submission", False),
    (AnalysisFailure("PRIVATE-TOKEN"), "invalid_report", False),
    (RuntimeError("ConnectionError: temporarily unavailable PRIVATE-TOKEN"), "adapter_error", False),
])
def test_classification_uses_types_and_never_raw_message(error, code, transient):
    result = classify_failure(error)
    assert result.code == code and result.transient is transient
    assert "PRIVATE-TOKEN" not in result.message


def test_transient_errors_retry_and_preserve_safe_history(reliable_input):
    path, submission, context = reliable_input

    async def scenario():
        waits = []

        async def fake_sleep(delay):
            waits.append(delay)

        adapter = SequenceAdapter([ConnectionError("SECRET-A"), ConnectionError("SECRET-B")])
        with ReliableRepository(path) as repository:
            repository.add_submission(submission)
            async with ReliableExecutor(repository, adapter, sleep=fake_sleep,
                                        policy=RetryPolicy(base_delay_seconds=0.1)) as executor:
                job = await executor.submit(submission.submission_id, "length", context, "transient")
                await executor.join()
            assert repository.get_job(job.job_id).status == "succeeded"
            assert repository.get_job(job.job_id).attempt_no == 1
            attempts = repository.list_attempts(job.job_id)
            assert [row["attempt_no"] for row in attempts] == [1, 2, 3]
            assert [row["status"] for row in attempts] == ["failed", "failed", "succeeded"]
            assert [row["retry_delay_seconds"] for row in attempts] == [0.1, 0.2, 0.0]
            assert adapter.calls == 3 and len(waits) == 2
            assert all(0 < actual <= maximum for actual, maximum in zip(waits, [0.1, 0.2]))
            assert repository.is_acknowledged(job.job_id)
            assert repository.get_submission(submission.submission_id) == submission
            events = repository.list_events()
            assert events and "SECRET-" not in json.dumps(events)
            assert all(set(row) == {"correlation_id", "job_id", "attempt_no", "status",
                                    "duration_ms", "error_code", "analyzer_version"} for row in events)

    asyncio.run(scenario())


@pytest.mark.parametrize("error", [RuntimeError("secret"), SyntaxError("secret"),
                                   SubmissionError("schema_error", "code", "secret")])
def test_permanent_failure_is_not_retried(reliable_input, error):
    path, submission, context = reliable_input

    async def scenario():
        adapter = SequenceAdapter([error])
        with ReliableRepository(path) as repository:
            repository.add_submission(submission)
            async with ReliableExecutor(repository, adapter) as executor:
                job = await executor.submit(submission.submission_id, "length", context, "permanent")
                await executor.join()
            assert repository.get_job(job.job_id).status == "failed"
            assert adapter.calls == len(repository.list_attempts(job.job_id)) == 1
            assert repository.get_report(job.job_id) is None
            assert "secret" not in repository.get_job(job.job_id).error_message

    asyncio.run(scenario())


def test_retry_budget_is_finite_and_one_failure_keeps_other_results(reliable_input):
    path, submission, context = reliable_input

    class Adapter:
        async def run(self, value, analyzer_id, context, options):
            if value.submission_id == "unavailable":
                raise ConnectionError("PRIVATE-TOKEN")
            return LengthAnalyzer().analyze(value, context)

    async def scenario():
        with ReliableRepository(path) as repository:
            repository.add_submission(submission)
            repository.add_submission(replace(submission, submission_id="unavailable"))
            async with ReliableExecutor(repository, Adapter(), policy=RetryPolicy(base_delay_seconds=0)) as executor:
                failed = await executor.submit("unavailable", "length", context, "unavailable")
                good = await executor.submit(submission.submission_id, "length", context, "good")
                await executor.join()
            assert len(repository.list_attempts(failed.job_id)) == 3
            assert repository.get_job(failed.job_id).status == "failed"
            assert repository.get_job(good.job_id).status == "succeeded"
            assert repository.get_report(good.job_id) is not None
            assert repository.get_report(failed.job_id) is None

    asyncio.run(scenario())


def test_cancel_during_backoff_stops_without_another_attempt(reliable_input):
    path, submission, context = reliable_input

    async def scenario():
        backoff = asyncio.Event()

        async def controlled_sleep(delay):
            backoff.set()
            await asyncio.Event().wait()

        adapter = SequenceAdapter([ConnectionError()])
        with ReliableRepository(path) as repository:
            repository.add_submission(submission)
            async with ReliableExecutor(repository, adapter, sleep=controlled_sleep) as executor:
                job = await executor.submit(submission.submission_id, "length", context, "backoff")
                await asyncio.wait_for(backoff.wait(), 2)
                assert (await executor.cancel(job.job_id)).status == "cancelled"
                await executor.join()
            assert adapter.calls == 1
            assert len(repository.list_attempts(job.job_id)) == 1
            assert repository.get_report(job.job_id) is None

    asyncio.run(scenario())


def test_real_process_preserves_typed_failure_and_cleanup(reliable_input):
    _, submission, context = reliable_input

    async def scenario():
        adapter = ReliableProcessAdapter()
        with pytest.raises(RemoteAnalysisError) as error:
            await adapter.run(submission, "length", context, JobOptions(behavior="error"))
        assert error.value.failure.code == "adapter_error" and not error.value.failure.transient
        assert error.value.analyzer_version == LengthAnalyzer().analyzer_version
        assert adapter.active_count == 0
        assert not multiprocessing.active_children()

    asyncio.run(scenario())


def test_jitter_is_seeded_per_job_and_attempt(reliable_input):
    path, submission, context = reliable_input
    with ReliableRepository(path) as repository:
        repository.add_submission(submission)
        job, _ = repository.create_reliable_job(submission.submission_id, "length", context, "jitter",
                    JobOptions(), RetryPolicy().to_dict(), "correlation")
        executor = ReliableExecutor(repository)
        policy = RetryPolicy(base_delay_seconds=0.1, max_delay_seconds=1, jitter_seconds=0.05)
        first = [executor._delay(policy, 42, job, i) for i in (1, 2, 3)]
        again = [executor._delay(policy, 42, job, i) for i in (3, 1, 2)]
        assert first == [again[1], again[2], again[0]]
        assert all(base <= value <= base + 0.05 for value, base in zip(first, [0.1, 0.2, 0.4]))
        assert first != [executor._delay(policy, 43, job, i) for i in (1, 2, 3)]


def test_invalid_python_is_permanent_in_real_process(reliable_input):
    path, original, context = reliable_input
    submission = replace(original, code="def broken(:\n")

    async def scenario():
        with ReliableRepository(path) as repository:
            repository.add_submission(submission)
            async with ReliableExecutor(repository) as executor:
                job = await executor.submit(submission.submission_id, "length", context, "bad-code")
                await executor.join()
            assert repository.get_job(job.job_id).status == "failed"
            assert repository.get_job(job.job_id).error_code == "invalid_source"
            assert len(repository.list_attempts(job.job_id)) == 1
            assert repository.get_report(job.job_id) is None
            assert not multiprocessing.active_children()

    asyncio.run(scenario())


def test_owner_cancellation_propagates_after_real_process_cleanup(reliable_input):
    path, submission, context = reliable_input

    async def scenario():
        adapter = ReliableProcessAdapter()
        with ReliableRepository(path) as repository:
            repository.add_submission(submission)
            executor = ReliableExecutor(repository, adapter)

            async def owner():
                async with executor:
                    await executor.submit(submission.submission_id, "length", context, "cancel-owner",
                                          JobOptions(behavior="hang", timeout_seconds=20))
                    await executor.join()

            task = asyncio.create_task(owner())
            await asyncio.wait_for(adapter.started.wait(), 10)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            job = repository.get_job_by_key("cancel-owner")
            assert job.status == "cancelled"
            assert repository.list_attempts(job.job_id)[0]["status"] == "cancelled"
            assert adapter.active_count == executor.active_count == 0
            assert not multiprocessing.active_children()

    asyncio.run(scenario())


@pytest.mark.parametrize("name, code, transient", [
    ("faulty-permanent", "adapter_error", False),
    ("faulty-transient", "dependency_unavailable", True),
])
def test_installed_plugin_failure_keeps_type_across_spawn(reliable_input, name, code, transient):
    _, submission, context = reliable_input

    async def scenario():
        adapter = ReliableProcessAdapter()
        with pytest.raises(RemoteAnalysisError) as error:
            await adapter.run(submission, name, context, JobOptions(plugins=True))
        assert error.value.failure.code == code and error.value.failure.transient is transient
        assert error.value.analyzer_version == "1.0"
        assert adapter.active_count == 0 and not multiprocessing.active_children()

    asyncio.run(scenario())


def test_reliable_queue_full_and_duplicate_key_do_not_create_another_job(reliable_input):
    path, submission, context = reliable_input

    async def scenario():
        with ReliableRepository(path) as repository:
            repository.add_submission(submission)
            adapter = SequenceAdapter()
            async with ReliableExecutor(repository, adapter, queue_limit=1) as executor:
                job = await executor.submit(submission.submission_id, "length", context, "same-key")
                same = await executor.submit(submission.submission_id, "length", context, "same-key")
                assert same.job_id == job.job_id and executor.pending_count == 1
                with pytest.raises(JobError) as error:
                    await executor.submit(submission.submission_id, "length", context, "queue-full")
                assert error.value.code == "queue_full"
                assert repository.get_job_by_key("queue-full") is None
                assert len(repository.list_reliable_jobs()) == 1
                await executor.join()
            assert adapter.calls == 1 and repository.get_submission(submission.submission_id) == submission

    asyncio.run(scenario())


def test_timeout_retries_stop_at_budget_and_cancel_every_attempt(reliable_input):
    path, submission, context = reliable_input

    async def scenario():
        class BlockingAdapter:
            def __init__(self):
                self.started = asyncio.Queue()
                self.cancelled = 0

            async def run(self, *args):
                self.started.put_nowait(True)
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    self.cancelled += 1
                    raise

        adapter = BlockingAdapter()
        with ReliableRepository(path) as repository:
            repository.add_submission(submission)
            async with ReliableExecutor(repository, adapter,
                                        policy=RetryPolicy(max_attempts=2, base_delay_seconds=0)) as executor:
                job = await executor.submit(submission.submission_id, "length", context, "timeout",
                                            JobOptions(timeout_seconds=0.03))
                for _ in range(2):
                    await asyncio.wait_for(adapter.started.get(), 2)
                await asyncio.wait_for(executor.join(), 2)
            assert adapter.cancelled == 2 and adapter.started.empty()
            assert repository.get_job(job.job_id).status == "failed"
            assert repository.get_job(job.job_id).error_code == "timeout"
            assert [row["error_code"] for row in repository.list_attempts(job.job_id)] == ["timeout", "timeout"]

    asyncio.run(scenario())


def test_invalid_report_is_permanent(reliable_input):
    path, submission, context = reliable_input

    class InvalidAdapter:
        async def run(self, *args):
            return {"unchecked": "PRIVATE-TOKEN"}

    async def scenario():
        with ReliableRepository(path) as repository:
            repository.add_submission(submission)
            async with ReliableExecutor(repository, InvalidAdapter()) as executor:
                job = await executor.submit(submission.submission_id, "length", context, "invalid-report")
                await executor.join()
            assert repository.get_job(job.job_id).error_code == "invalid_report"
            assert len(repository.list_attempts(job.job_id)) == 1
            assert repository.get_report(job.job_id) is None
            assert "PRIVATE-TOKEN" not in json.dumps(repository.list_events())

    asyncio.run(scenario())


def test_resume_respects_queue_limit_and_persisted_policy(reliable_input):
    path, submission, context = reliable_input
    with ReliableRepository(path) as repository:
        repository.add_submission(submission)
        jobs = [repository.create_reliable_job(submission.submission_id, "length", context,
                f"pending-{i}", JobOptions(), RetryPolicy().to_dict(), f"correlation-{i}")[0]
                for i in range(5)]

    async def scenario():
        adapter = SequenceAdapter()
        with ReliableRepository(path) as repository:
            async with ReliableExecutor(repository, adapter, queue_limit=1, concurrency_limit=2) as executor:
                restored = await executor.resume()
                await executor.join()
                assert len(restored) == 5 and executor.peak_running <= 2
            assert adapter.calls == 5
            assert all(repository.get_job(job.job_id).status == "succeeded" for job in jobs)

    asyncio.run(scenario())


def test_crash_interruption_consumes_attempt_budget(reliable_input):
    path, submission, context = reliable_input
    with ReliableRepository(path) as repository:
        repository.add_submission(submission)
        job, _ = repository.create_reliable_job(submission.submission_id, "length", context, "interrupted",
                    JobOptions(), RetryPolicy(max_attempts=2, base_delay_seconds=0).to_dict(), "correlation")
        repository.start(job.job_id)
        repository.begin_attempt(job.job_id, "1.0")

    async def scenario():
        adapter = SequenceAdapter([ConnectionError()])
        with ReliableRepository(path) as repository:
            async with ReliableExecutor(repository, adapter, policy=RetryPolicy(max_attempts=9)) as executor:
                await executor.resume()
                await executor.join()
            attempts = repository.list_attempts(job.job_id)
            assert [item["status"] for item in attempts] == ["interrupted", "failed"]
            assert repository.get_job(job.job_id).status == "failed" and adapter.calls == 1

    asyncio.run(scenario())


def test_recovery_keeps_permanent_reason_when_last_attempt_used_entire_budget(reliable_input):
    path, submission, context = reliable_input
    with ReliableRepository(path) as repository:
        repository.add_submission(submission)
        job, _ = repository.create_reliable_job(
            submission.submission_id, "length", context, "permanent-before-finish", JobOptions(),
            RetryPolicy(max_attempts=1).to_dict(), "permanent-correlation",
        )
        repository.start(job.job_id)
        repository.begin_attempt(job.job_id, "1.0")
        repository.finish_attempt(job.job_id, 1, "failed", "invalid_source", 2)
        history = repository.list_attempts(job.job_id)
        # Остановка после записи постоянной ошибки, но до завершения внешнего job.
        assert repository.get_job(job.job_id).status == "running"

    async def scenario():
        adapter = SequenceAdapter()
        with ReliableRepository(path) as repository:
            async with ReliableExecutor(repository, adapter) as executor:
                await executor.resume()
                await executor.join()
            final = repository.get_job(job.job_id)
            assert final.status == "failed" and final.error_code == "invalid_source"
            assert adapter.calls == 0
            assert repository.list_attempts(job.job_id) == history
            assert repository.get_report(job.job_id) is None
            assert repository.recover_unfinished()["resumed_job_ids"] == []
            assert repository.get_job(job.job_id) == final

    asyncio.run(scenario())


@pytest.mark.parametrize("point", ["before_save", "after_save"])
def test_simulated_crash_recovers_once_and_keeps_canonical_report(reliable_input, point):
    path, submission, context = reliable_input

    class Crash(BaseException):
        pass

    def crash_hook(current, job_id):
        if current == point:
            raise Crash()

    async def scenario():
        first = SequenceAdapter()
        with ReliableRepository(path) as repository:
            repository.add_submission(submission)
            async with ReliableExecutor(repository, first, crash_hook=crash_hook,
                                        policy=RetryPolicy(base_delay_seconds=0)) as executor:
                job = await executor.submit(submission.submission_id, "length", context, "crash")
                with pytest.raises(Crash):
                    await executor.join()
            original = repository.get_report(job.job_id)
            assert (original is None) == (point == "before_save")
            assert not repository.is_acknowledged(job.job_id)
        second = SequenceAdapter()
        with ReliableRepository(path) as repository:
            async with ReliableExecutor(repository, second) as executor:
                await executor.resume()
                await executor.join()
            assert repository.get_job(job.job_id).status == "succeeded"
            assert repository.is_acknowledged(job.job_id)
            assert second.calls == (1 if point == "before_save" else 0)
            final = repository.get_report(job.job_id)
            assert final is not None
            if original is not None:
                assert final == original
            assert repository.connection.execute("SELECT count(*) FROM reports").fetchone()[0] == 1

    asyncio.run(scenario())


def test_resume_waits_for_persisted_retry_deadline(reliable_input):
    path, submission, context = reliable_input
    with ReliableRepository(path) as repository:
        repository.add_submission(submission)
        job, _ = repository.create_reliable_job(submission.submission_id, "length", context, "saved-delay",
                    JobOptions(), RetryPolicy(max_attempts=2).to_dict(), "correlation")
        repository.start(job.job_id)
        attempt = repository.begin_attempt(job.job_id, "1.1")
        repository.finish_attempt(job.job_id, attempt["attempt_no"], "failed", "dependency_unavailable",
                                  1.0, retry_delay_seconds=60)
        deadline = repository.list_attempts(job.job_id)[0]["next_attempt_at"]

    async def scenario():
        waits = []

        async def fake_sleep(delay):
            waits.append(delay)

        adapter = SequenceAdapter()
        with ReliableRepository(path) as repository:
            async with ReliableExecutor(repository, adapter, sleep=fake_sleep,
                                        policy=RetryPolicy(max_attempts=1, base_delay_seconds=0)) as executor:
                await executor.resume()
                await executor.join()
            assert adapter.calls == 1 and len(waits) == 1 and 0 < waits[0] <= 60
            assert repository.list_attempts(job.job_id)[0]["next_attempt_at"] == deadline
            assert repository.get_job(job.job_id).status == "succeeded"

    asyncio.run(scenario())
