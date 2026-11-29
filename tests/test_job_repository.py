"""Контракт истории в памяти, неизменяемость и атомарное завершение."""

import json
from dataclasses import asdict, replace
from datetime import datetime

import pytest

from school_lab.analyzers import LengthAnalyzer
from school_lab.hashing import stable_hash, submission_hash
from school_lab.job_models import JobError, JobOptions
from school_lab.job_repository import InMemoryJobRepository
from school_lab.models import Assignment, Evidence, Finding
from school_lab.parsing import parse_submission
from school_lab.reports import AnalysisContext, validate_report


@pytest.fixture
def repository():
    """Вход: нет; выход: открытое хранилище в памяти, закрываемое после теста."""
    with InMemoryJobRepository() as value:
        yield value


@pytest.fixture
def sample(raw_submission):
    """Вход: JSON сдачи; выход: модель и подходящий контекст."""
    submission = parse_submission(raw_submission)
    context = AnalysisContext(Assignment(submission.assignment_id, "", ()))
    return submission, context


def create(repository, sample, key="request-1", **changes):
    """Вход: репозиторий, пример и параметры; выход: новая либо прежняя попытка."""
    submission, context = sample
    repository.add_submission(submission)
    return repository.create_job(
        submission.submission_id, changes.get("analyzer_id", "length"),
        changes.get("context", context), key, changes.get("options", JobOptions()),
    )


def test_submission_id_is_immutable_and_new_version_has_new_id(repository, sample):
    submission, _ = sample
    assert repository.add_submission(submission) == "accepted"
    assert repository.add_submission(submission) == "duplicate"
    with pytest.raises(JobError) as exc:
        repository.add_submission(replace(submission, code="print(99)\n"))
    assert exc.value.code == "conflict"
    assert repository.get_submission(submission.submission_id) == submission
    newer = replace(submission, submission_id="version-2", code="print(99)\n")
    assert repository.add_submission(newer) == "accepted"
    assert repository.get_submission("version-2") == newer


def test_mutable_input_declaration_cannot_change_saved_submission(repository, sample):
    submission, _ = sample
    declaration = asdict(submission.ai_declaration)
    value = replace(submission, ai_declaration=declaration)
    assert repository.add_submission(value) == "accepted"
    declaration["verified_by_student"] = not declaration["verified_by_student"]
    saved = repository.get_submission(submission.submission_id)
    assert saved == submission
    assert submission_hash(saved) == submission_hash(submission)
    assert repository.add_submission(submission) == "duplicate"


def test_job_context_keeps_original_requirements_after_input_mutation(repository, sample):
    submission, context = sample
    requirements = ["Initial requirement"]
    context = replace(context, assignment=replace(context.assignment, requirements=requirements))
    job, _ = create(repository, sample, context=context)
    requirements.append("Changed after enqueue")
    saved = repository.get_job(job.job_id)
    assert saved == job
    assert saved.context.assignment.requirements == ("Initial requirement",)
    assert saved.config_hash == stable_hash(saved.context.config_payload())
    with pytest.raises(JobError) as exc:
        create(repository, sample, context=context)
    assert exc.value.code == "conflict"
    running = repository.start(job.job_id)
    report = LengthAnalyzer().analyze(submission, running.context)
    succeeded = repository.complete_success(job.job_id, report)
    assert succeeded.config_hash == repository.get_report(job.job_id).config_hash == job.config_hash


@pytest.mark.parametrize("changes", [
    {"allowed_template": 42}, {"requirements": "text"}, {"requirements": [12]},
])
def test_invalid_assignment_fields_are_rejected_before_job(repository, sample, changes):
    context = replace(sample[1], assignment=replace(sample[1].assignment, **changes))
    with pytest.raises(JobError) as exc:
        create(repository, sample, context=context)
    assert exc.value.code == "configuration_error"
    assert repository.list_jobs() == []


def test_same_key_returns_same_job_and_original_execution_settings(repository, sample):
    job, created = create(repository, sample)
    repeated, created_again = create(
        repository, sample, options=JobOptions(timeout_seconds=19, behavior="delay"),
    )
    assert created and not created_again
    assert repeated == job and repeated.options == JobOptions()
    assert repository.list_jobs() == [job]
    assert job.submission_hash == submission_hash(sample[0])
    assert job.config_hash == stable_hash(sample[1].config_payload())
    assert job.attempt_no == 1 and job.status == "pending"
    assert job.started_at is None and job.finished_at is None
    assert datetime.fromisoformat(job.created_at).utcoffset().total_seconds() == 0


@pytest.mark.parametrize("change", ["submission", "analyzer", "config", "template"])
def test_same_key_other_payload_is_conflict(repository, sample, change):
    original, _ = create(repository, sample)
    submission, context = sample
    analyzer = "length"
    if change == "submission":
        submission = replace(submission, submission_id="new-version", code="print(9)\n")
        repository.add_submission(submission)
    elif change == "analyzer":
        analyzer = "template"
    elif change == "config":
        context = replace(context, config_version="2")
    else:
        context = replace(context, assignment=replace(context.assignment, allowed_template=submission.code))
    with pytest.raises(JobError) as exc:
        repository.create_job(submission.submission_id, analyzer, context, "request-1", JobOptions())
    assert exc.value.code == "conflict"
    assert repository.list_jobs() == [original]


def test_retry_after_failure_is_new_key_and_attempt(repository, sample):
    original, _ = create(repository, sample)
    running = repository.start(original.job_id)
    failed = repository.finish(original.job_id, "failed", "adapter_error", "Controlled failure")
    assert failed.started_at == running.started_at and failed.finished_at
    repeated, created = create(repository, sample)
    assert repeated == failed and not created
    retry, created = create(repository, sample, key="retry-2")
    assert created and retry.job_id != original.job_id
    assert retry.attempt_no == 2 and retry.status == "pending"
    assert repository.list_jobs() == [failed, retry]
    assert repository.get_report(original.job_id) is None


def test_success_and_report_are_available_together(repository, sample):
    job, _ = create(repository, sample)
    running = repository.start(job.job_id)
    assert running.status == "running" and running.started_at
    report = LengthAnalyzer().analyze(*sample)
    complete = repository.complete_success(job.job_id, report)
    saved = repository.get_report(job.job_id)
    assert complete.status == "succeeded" and complete.finished_at
    assert complete.error_code is None and complete.error_message is None
    assert saved == report
    assert isinstance(saved.findings, tuple) and isinstance(saved.findings[0], Finding)
    assert isinstance(saved.findings[0].evidence, tuple)
    assert isinstance(saved.findings[0].evidence[0], Evidence)
    validate_report(saved, *sample)
    assert repository.get_job_by_key(job.idempotency_key) == complete
    assert json.loads(json.dumps(complete.to_dict()))["status"] == "succeeded"


@pytest.mark.parametrize("started", [False, True])
def test_cancel_pending_or_running_preserves_attempt(repository, sample, started):
    job, _ = create(repository, sample)
    if started:
        repository.start(job.job_id)
    cancelled = repository.finish(job.job_id, "cancelled", "cancelled", "Requested cancellation")
    assert cancelled.status == "cancelled" and cancelled.finished_at
    assert (cancelled.started_at is not None) == started
    assert repository.get_report(job.job_id) is None
    assert repository.get_submission(job.submission_id) == sample[0]


@pytest.mark.parametrize("terminal", ["succeeded", "failed", "cancelled"])
def test_terminal_attempt_cannot_be_reused(repository, sample, terminal):
    job, _ = create(repository, sample)
    repository.start(job.job_id)
    report = LengthAnalyzer().analyze(*sample)
    final = (repository.complete_success(job.job_id, report) if terminal == "succeeded"
             else repository.finish(job.job_id, terminal, terminal, "Final state"))
    for operation in (
        lambda: repository.start(job.job_id),
        lambda: repository.finish(job.job_id, "failed", "changed", "Cannot change"),
        lambda: repository.complete_success(job.job_id, report),
    ):
        with pytest.raises(JobError) as exc:
            operation()
        assert exc.value.code == "invalid_state"
    assert repository.get_job(job.job_id) == final


def test_success_cannot_be_set_without_report(repository, sample):
    job, _ = create(repository, sample)
    running = repository.start(job.job_id)
    with pytest.raises(JobError) as exc:
        repository.finish(job.job_id, "succeeded", "", "")
    assert exc.value.code == "invalid_state"
    assert repository.get_job(job.job_id) == running
    assert repository.get_report(job.job_id) is None


@pytest.mark.parametrize("change", ["submission_hash", "config_hash", "analyzer_id", "evidence"])
def test_invalid_report_leaves_job_running_without_partial_result(repository, sample, change):
    job, _ = create(repository, sample)
    running = repository.start(job.job_id)
    report = LengthAnalyzer().analyze(*sample)
    if change == "evidence":
        finding = replace(report.findings[0], evidence=(Evidence(job.submission_id, "code", 1, 999),))
        report = replace(report, findings=(finding,))
    else:
        report = replace(report, **{change: "wrong-value"})
    with pytest.raises(JobError) as exc:
        repository.complete_success(job.job_id, report)
    assert exc.value.code == "invalid_report"
    assert repository.get_job(job.job_id) == running
    assert repository.get_report(job.job_id) is None


@pytest.mark.parametrize("field", ["submission_hash", "config_hash"])
def test_report_must_match_hashes_recorded_when_job_was_queued(repository, sample, field):
    job, _ = create(repository, sample)
    running = repository.start(job.job_id)
    # Имитируем несогласованную сохранённую запись: контекст и сдача остались прежними.
    inconsistent = replace(running, **{field: "0" * 64})
    repository._put_job(inconsistent)
    report = LengthAnalyzer().analyze(*sample)
    with pytest.raises(JobError) as exc:
        repository.complete_success(job.job_id, report)
    assert exc.value.code == "invalid_report"
    assert repository.get_job(job.job_id) == inconsistent
    assert repository.get_report(job.job_id) is None


def test_write_failure_rolls_back_report_and_status(repository, sample, monkeypatch):
    """Сбой после записи отчёта не оставляет частичного результата в памяти."""
    job, _ = create(repository, sample)
    running = repository.start(job.job_id)
    report = LengthAnalyzer().analyze(*sample)
    original = repository._put_job

    def reject_success(value):
        if value.status == "succeeded":
            raise OSError("simulated write failure")
        original(value)

    monkeypatch.setattr(repository, "_put_job", reject_success)
    with pytest.raises(OSError, match="write failure"):
        repository.complete_success(job.job_id, report)
    assert repository.get_job(job.job_id) == running
    assert repository.get_report(job.job_id) is None
    monkeypatch.setattr(repository, "_put_job", original)
    assert repository.complete_success(job.job_id, report).status == "succeeded"



def test_missing_job_and_submission_are_explicit(repository, sample):
    submission, context = sample
    assert repository.get_submission("missing") is None
    assert repository.get_job("missing") is None
    assert repository.get_job_by_key("missing") is None
    assert repository.get_report("missing") is None
    with pytest.raises(JobError) as exc:
        repository.create_job(submission.submission_id, "length", context, "request", JobOptions())
    assert exc.value.code == "not_found"
    with pytest.raises(JobError) as exc:
        repository.start("missing")
    assert exc.value.code == "not_found"
    assert repository.list_jobs() == []


def test_wrong_assignment_is_rejected_before_new_job(repository, sample):
    submission, context = sample
    repository.add_submission(submission)
    context = replace(context, assignment=Assignment("another-task", "", ()))
    with pytest.raises(JobError) as exc:
        repository.create_job(submission.submission_id, "length", context, "request", JobOptions())
    assert exc.value.code == "configuration_error"
    assert repository.list_jobs() == []


def test_close_is_idempotent_and_prevents_use(repository):
    repository.close()
    repository.close()
    with pytest.raises(JobError) as exc:
        repository.list_jobs()
    assert exc.value.code == "storage_closed"


@pytest.mark.parametrize("changes", [
    {"timeout_seconds": 0}, {"timeout_seconds": -1}, {"timeout_seconds": True},
    {"timeout_seconds": float("inf")}, {"delay_seconds": -1}, {"delay_seconds": float("nan")},
    {"timeout_seconds": 10**400}, {"delay_seconds": 10**400},
    {"behavior": "unknown"}, {"cpu_iterations": 0}, {"cpu_iterations": True}, {"plugins": "false"},
])
def test_execution_options_are_checked(changes):
    with pytest.raises(JobError) as exc:
        JobOptions(**changes)
    assert exc.value.code == "configuration_error"
