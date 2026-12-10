"""Атомарность результата, повтор сохранения и безопасный журнал попыток."""

import json
import sqlite3
from dataclasses import replace

import pytest

from school_lab.analyzers import LengthAnalyzer
from school_lab.job_models import JobError, JobOptions
from school_lab.job_repository import SQLiteJobRepository
from school_lab.models import Assignment
from school_lab.parsing import parse_submission
from school_lab.reliability_repository import EVENT_FIELDS, ReliableRepository
from school_lab.reports import AnalysisContext


@pytest.fixture
def persistent_case(temp_dir, raw_submission):
    """Вход: временная папка и JSON; выход: путь, сдача, контекст и политика."""
    submission = parse_submission(raw_submission)
    context = AnalysisContext(Assignment(submission.assignment_id, "", ()))
    return temp_dir / "reliable.sqlite3", submission, context, {"max_attempts": 3, "seed": 42}


def create(repository, case, key="first"):
    """Вход: хранилище и образец; выход: зарегистрированный job."""
    _, submission, context, policy = case
    repository.add_submission(submission)
    return repository.create_reliable_job(submission.submission_id, "length", context, key,
                                           JobOptions(), policy, "correlation-1")[0]


def start(repository, job):
    """Вход: pending job; выход: первая активная попытка."""
    repository.start(job.job_id)
    return repository.begin_attempt(job.job_id, "1.0")


def test_registration_is_atomic_with_job_and_preserves_first_policy(persistent_case):
    path, submission, context, policy = persistent_case
    with ReliableRepository(path) as repository:
        repository.add_submission(submission)
        with pytest.raises(JobError):
            repository.create_reliable_job(submission.submission_id, "length", context, "bad",
                                            JobOptions(), policy, "invalid\ncorrelation")
        assert repository.get_job_by_key("bad") is None
        assert repository.list_events() == []
        job = create(repository, persistent_case)
        other_policy = {"max_attempts": 9}
        repeated, created = repository.create_reliable_job(
            submission.submission_id, "length", context, "first", JobOptions(timeout_seconds=9),
            other_policy, "new-correlation",
        )
        assert not created and repeated == job
        assert repository.get_policy(job.job_id) == {"policy": policy, "correlation_id": "correlation-1"}
        policy["max_attempts"] = 100
        assert repository.get_policy(job.job_id)["policy"]["max_attempts"] == 3
        assert repository.list_reliable_jobs() == [job]


def test_atomic_create_rejects_changed_payload_under_same_key(persistent_case):
    path, submission, context, policy = persistent_case
    with ReliableRepository(path) as repository:
        job = create(repository, persistent_case)
        with pytest.raises(JobError) as exc:
            repository.create_reliable_job(submission.submission_id, "length", replace(context, config_version="2"),
                                            "first", JobOptions(), policy, "correlation-1")
        assert exc.value.code == "conflict"
        assert repository.list_reliable_jobs() == [job]


def test_repeated_result_returns_one_canonical_report(persistent_case):
    path, submission, context, _ = persistent_case
    with ReliableRepository(path) as repository:
        job = create(repository, persistent_case)
        attempt = start(repository, job)
        report = LengthAnalyzer().analyze(submission, context)
        canonical = repository.save_result(job.job_id, attempt["attempt_no"], report, 12.0)
        events = repository.list_events()
        later = replace(report, report_id="another-report-id", created_at="2026-12-08T10:00:00+00:00")
        assert repository.save_result(job.job_id, attempt["attempt_no"], later, 15.0) == canonical
        assert repository.list_events() == events
        assert repository.connection.execute("SELECT count(*) FROM reports").fetchone()[0] == 1
        assert repository.list_attempts(job.job_id)[0]["duration_ms"] == 12.0
        changed = replace(later, findings=(replace(later.findings[0], explanation="Another result"),))
        with pytest.raises(JobError) as exc:
            repository.save_result(job.job_id, attempt["attempt_no"], changed, 20)
        assert exc.value.code == "conflict"
        assert repository.get_report(job.job_id) == report
        repository.acknowledge(job.job_id)
        after_ack = repository.list_events()
        repository.acknowledge(job.job_id)
        assert repository.list_events() == after_ack
        assert repository.is_acknowledged(job.job_id)


def test_save_failure_rolls_back_report_job_attempt_and_event(persistent_case):
    path, submission, context, _ = persistent_case
    with ReliableRepository(path) as repository:
        job = create(repository, persistent_case)
        attempt = start(repository, job)
        before = repository.list_events()
        running = repository.get_job(job.job_id)
        repository.connection.executescript("""
            CREATE TRIGGER reject_success BEFORE UPDATE OF status ON jobs
            WHEN NEW.status = 'succeeded'
            BEGIN SELECT RAISE(ABORT, 'controlled failure'); END;
        """)
        report = LengthAnalyzer().analyze(submission, context)
        with pytest.raises(sqlite3.IntegrityError):
            repository.save_result(job.job_id, attempt["attempt_no"], report, 4)
        assert repository.get_report(job.job_id) is None
        assert repository.get_job(job.job_id) == running
        assert repository.list_attempts(job.job_id) == [attempt]
        assert repository.list_events() == before
        assert not repository.connection.in_transaction
        repository.connection.execute("DROP TRIGGER reject_success")
        assert repository.save_result(job.job_id, attempt["attempt_no"], report, 4) == report


def test_invalid_result_cannot_end_attempt_or_publish_success(persistent_case):
    path, submission, context, _ = persistent_case
    with ReliableRepository(path) as repository:
        job = create(repository, persistent_case)
        attempt = start(repository, job)
        report = replace(LengthAnalyzer().analyze(submission, context), config_hash="wrong")
        with pytest.raises(JobError) as exc:
            repository.save_result(job.job_id, attempt["attempt_no"], report, 1)
        assert exc.value.code == "invalid_report"
        assert repository.get_job(job.job_id).status == "running"
        assert repository.list_attempts(job.job_id) == [attempt]
        assert repository.get_report(job.job_id) is None


def test_active_and_terminal_attempts_cannot_be_overwritten(persistent_case):
    path, _, _, _ = persistent_case
    with ReliableRepository(path) as repository:
        job = create(repository, persistent_case)
        start(repository, job)
        with pytest.raises(JobError):
            repository.begin_attempt(job.job_id, "1.0")
        with pytest.raises(JobError):
            repository.acknowledge(job.job_id)
        repository.finish_attempt(job.job_id, 1, "failed", "invalid_source", 2)
        original = repository.list_attempts(job.job_id)
        with pytest.raises(JobError):
            repository.finish_attempt(job.job_id, 1, "failed", "adapter_error", 3)
        with pytest.raises(JobError):
            repository.set_attempt_version(job.job_id, 1, "2.0")
        assert repository.list_attempts(job.job_id) == original


def test_structured_events_and_diagnostics_do_not_contain_source_or_error_text(persistent_case):
    path, submission, _, _ = persistent_case
    secret = "SECRET_TOKEN_do_not_log"
    with ReliableRepository(path) as repository:
        job = create(repository, persistent_case)
        repository.start(job.job_id)
        repository.begin_attempt(job.job_id, "unknown")
        repository.set_attempt_version(job.job_id, 1, "1.2")
        repository.finish_attempt(job.job_id, 1, "failed", secret + submission.code, 3,
                                  analyzer_version="invalid version\n" + secret)
        events = repository.list_events()
        assert all(set(event) == set(EVENT_FIELDS) for event in events)
        serialized = json.dumps({"events": events, "summary": repository.diagnostics()})
        assert secret not in serialized and submission.code not in serialized
        assert events[-1]["error_code"] == "adapter_error"
        assert events[-1]["analyzer_version"] == "unknown"
        assert repository.diagnostics()["duration_ms"] == {"total": 3, "mean": 3}


def test_old_jobs_and_reports_remain_usable(persistent_case):
    path, submission, context, _ = persistent_case
    with SQLiteJobRepository(path) as old:
        old.add_submission(submission)
        pending, _ = old.create_job(submission.submission_id, "length", context, "legacy", JobOptions())
    with ReliableRepository(path) as repository:
        assert repository.recover_unfinished() == {"resumed_job_ids": [], "acknowledged_job_ids": []}
        assert repository.get_job(pending.job_id) == pending
        repository.start(pending.job_id)
        report = LengthAnalyzer().analyze(submission, context)
        repository.complete_success(pending.job_id, report)
    with SQLiteJobRepository(path) as old:
        assert old.get_report(pending.job_id) == report
        assert old.get_job(pending.job_id).status == "succeeded"


def test_cancel_before_start_is_present_in_structured_journal(persistent_case):
    path, _, _, _ = persistent_case
    with ReliableRepository(path) as repository:
        job = create(repository, persistent_case)
        repository.finish(job.job_id, "cancelled", "cancelled", "Cancellation requested")
        final = repository.list_events()[-1]
        assert final["status"] == "cancelled" and final["attempt_no"] == 0
        assert final["error_code"] == "cancelled"
        assert repository.diagnostics()["completed_job_ids"] == [job.job_id]


def test_terminal_job_and_its_event_roll_back_together(persistent_case):
    path, _, _, _ = persistent_case
    with ReliableRepository(path) as repository:
        job = create(repository, persistent_case)
        events = repository.list_events()
        repository.connection.executescript("""
            CREATE TRIGGER reject_terminal_event BEFORE INSERT ON execution_events
            WHEN NEW.status = 'cancelled'
            BEGIN SELECT RAISE(ABORT, 'journal unavailable'); END;
        """)
        with pytest.raises(sqlite3.IntegrityError):
            repository.finish(job.job_id, "cancelled", "cancelled", "Requested")
        assert repository.get_job(job.job_id) == job
        assert repository.list_events() == events


def test_crash_after_computation_restarts_same_job_with_new_execution(persistent_case):
    path, submission, context, _ = persistent_case
    with ReliableRepository(path) as repository:
        job = create(repository, persistent_case)
        start(repository, job)
        LengthAnalyzer().analyze(submission, context)
    with ReliableRepository(path) as reopened:
        assert reopened.get_job(job.job_id).status == "running"
        assert reopened.get_report(job.job_id) is None
        recovery = reopened.recover_unfinished()
        assert recovery == {"resumed_job_ids": [job.job_id], "acknowledged_job_ids": []}
        interrupted = reopened.list_attempts(job.job_id)[0]
        assert interrupted["status"] == "interrupted"
        assert interrupted["error_code"] == "interrupted"
        reopened.start(job.job_id)
        attempt = reopened.begin_attempt(job.job_id, "1.0")
        assert attempt["attempt_no"] == 2
        report = LengthAnalyzer().analyze(submission, context)
        reopened.save_result(job.job_id, 2, report, 8)
        assert reopened.list_attempts(job.job_id)[0] == interrupted
        assert reopened.get_submission(submission.submission_id) == submission
        assert reopened.diagnostics()["retries"] == 1


def test_crash_after_save_only_acknowledges_without_new_execution(persistent_case):
    path, submission, context, _ = persistent_case
    with ReliableRepository(path) as repository:
        job = create(repository, persistent_case)
        start(repository, job)
        report = LengthAnalyzer().analyze(submission, context)
        repository.save_result(job.job_id, 1, report, 10)
        terminal = repository.get_job(job.job_id)
        attempts = repository.list_attempts(job.job_id)
        assert not repository.is_acknowledged(job.job_id)
    with ReliableRepository(path) as reopened:
        assert reopened.recover_unfinished() == {"resumed_job_ids": [], "acknowledged_job_ids": [job.job_id]}
        assert reopened.get_job(job.job_id) == terminal
        assert reopened.list_attempts(job.job_id) == attempts
        assert reopened.get_report(job.job_id) == report
        assert reopened.recover_unfinished() == {"resumed_job_ids": [], "acknowledged_job_ids": []}
        assert reopened.diagnostics()["completed_job_ids"] == [job.job_id]


def test_failed_attempt_and_backoff_survive_recovery(persistent_case):
    path, _, _, _ = persistent_case
    with ReliableRepository(path) as repository:
        job = create(repository, persistent_case)
        start(repository, job)
        repository.finish_attempt(job.job_id, 1, "failed", "dependency_unavailable", 7,
                                  retry_delay_seconds=10, analyzer_version="1.2")
        previous = repository.list_attempts(job.job_id)[0]
        assert previous["next_attempt_at"] and previous["retry_delay_seconds"] == 10
    with ReliableRepository(path) as reopened:
        assert reopened.recover_unfinished()["resumed_job_ids"] == [job.job_id]
        assert reopened.list_attempts(job.job_id) == [previous]
        assert reopened.schedule_retry(job.job_id, 1, 20) == previous


def test_interrupted_retry_deadline_is_assigned_once(persistent_case):
    path, _, _, _ = persistent_case
    with ReliableRepository(path) as repository:
        job = create(repository, persistent_case)
        start(repository, job)
        repository.recover_unfinished()
        planned = repository.schedule_retry(job.job_id, 1, 0)
        assert planned["next_attempt_at"] is not None
        assert planned["status"] == "interrupted" and planned["error_code"] == "interrupted"
        before = repository.list_events()
        assert repository.schedule_retry(job.job_id, 1, 999) == planned
        assert repository.list_events() == before


def test_crash_after_attempt_cancellation_does_not_restart_it(persistent_case):
    path, _, _, _ = persistent_case
    with ReliableRepository(path) as repository:
        job = create(repository, persistent_case)
        start(repository, job)
        repository.finish_attempt(job.job_id, 1, "cancelled", "cancelled", 3)
        cancelled_attempt = repository.list_attempts(job.job_id)
    with ReliableRepository(path) as reopened:
        assert reopened.recover_unfinished() == {"resumed_job_ids": [], "acknowledged_job_ids": []}
        assert reopened.get_job(job.job_id).status == "cancelled"
        assert reopened.list_attempts(job.job_id) == cancelled_attempt
        assert reopened.list_events()[-1]["status"] == "cancelled"
