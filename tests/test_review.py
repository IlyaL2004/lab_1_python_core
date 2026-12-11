"""Ручное решение не выводится из score; история и доступ студента сохраняются."""

from dataclasses import FrozenInstanceError, replace

import pytest

from school_lab.analyzers import LengthAnalyzer
from school_lab.job_models import JobError, JobOptions
from school_lab.models import Assignment
from school_lab.parsing import parse_submission
from school_lab.reliability_repository import ReliableRepository
from school_lab.reports import AnalysisContext
from school_lab.review import ReviewService


@pytest.fixture
def reviewed_case(temp_dir, raw_submission):
    """Вход: образец и временная папка; выход: БД, сдача и машинный отчёт."""
    path = temp_dir / "review.sqlite3"
    submission = parse_submission(raw_submission)
    context = AnalysisContext(Assignment(submission.assignment_id, "", ()))
    with ReliableRepository(path) as repository:
        repository.add_submission(submission)
        job, _ = repository.create_reliable_job(submission.submission_id, "length", context, "request",
                                                JobOptions(), {"max_attempts": 1}, "review-correlation")
        repository.start(job.job_id)
        repository.begin_attempt(job.job_id, "1.0")
        report = LengthAnalyzer().analyze(submission, context)
        report = replace(report, review_required=True)
        repository.save_result(job.job_id, 1, report, 5)
    return path, submission, report


def test_analyzer_creates_no_teacher_decisions_even_when_review_is_required(reviewed_case):
    path, _, report = reviewed_case
    with ReliableRepository(path) as repository:
        assert report.review_required
        assert repository.list_decisions(report.report_id) == []
        assert repository.connection.execute("SELECT count(*) FROM teacher_decisions").fetchone()[0] == 0


@pytest.mark.parametrize("rationale", ["", " \t\n"])
def test_policy_violation_requires_human_explanation(reviewed_case, rationale):
    path, _, report = reviewed_case
    with ReliableRepository(path) as repository:
        with pytest.raises(JobError) as exc:
            ReviewService(repository).add_decision(report.report_id, "teacher-1", "policy_violation", rationale)
        assert exc.value.code == "configuration_error"
        assert repository.list_decisions(report.report_id) == []


def test_two_teachers_keep_both_decisions_and_original_report_after_restart(reviewed_case):
    path, _, report = reviewed_case
    with ReliableRepository(path) as repository:
        service = ReviewService(repository)
        first = service.add_decision(report.report_id, "teacher-1", "needs_clarification", "Explain this section")
        second = service.add_decision(report.report_id, "teacher-2", "no_issue", "Explanation accepted")
        assert first.decision_id != second.decision_id
        with pytest.raises(FrozenInstanceError):
            first.outcome = "policy_violation"
        assert repository.get_report_by_id(report.report_id) == report
    with ReliableRepository(path) as reopened:
        assert reopened.list_decisions(report.report_id) == [first, second]
        assert reopened.get_report_by_id(report.report_id) == report


def test_student_receives_only_own_report_and_public_feedback(reviewed_case):
    path, submission, report = reviewed_case
    with ReliableRepository(path) as repository:
        decision = repository.add_decision(report.report_id, "teacher-1", "policy_violation", "Specific reason")
        own = repository.student_view(report.report_id, submission.student_id)
        assert own["report"]["report_id"] == report.report_id
        assert own["feedback"] == [{"outcome": decision.outcome, "rationale": decision.rationale,
                                    "created_at": decision.created_at}]
        assert "teacher_id" not in own["feedback"][0]
        for report_id, student_id in ((report.report_id, "other-student"), ("missing", submission.student_id)):
            with pytest.raises(JobError) as exc:
                repository.student_view(report_id, student_id)
            assert exc.value.code == "not_found"


@pytest.mark.parametrize("outcome, rationale", [("automatic_guilty", "reason"), ("no_issue", None)])
def test_invalid_decision_fields_leave_history_empty(reviewed_case, outcome, rationale):
    path, _, report = reviewed_case
    with ReliableRepository(path) as repository:
        with pytest.raises(JobError) as exc:
            repository.add_decision(report.report_id, "teacher-1", outcome, rationale)
        assert exc.value.code == "configuration_error"
        assert repository.list_decisions(report.report_id) == []


def test_decision_cannot_reference_unknown_report(reviewed_case):
    path, _, _ = reviewed_case
    with ReliableRepository(path) as repository:
        with pytest.raises(JobError) as exc:
            repository.add_decision("missing", "teacher-1", "no_issue", "")
        assert exc.value.code == "not_found"
