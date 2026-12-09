"""Команда run: смешанный пакет, повтор ключа и совместимость с analyze."""

import json
from pathlib import Path
import subprocess
import sys

import pytest

from school_lab.cli import main
from school_lab.job_models import JobOptions
from school_lab.job_repository import SQLiteJobRepository
from school_lab.models import Assignment
from school_lab.parsing import parse_submission
from school_lab.reliability import RetryPolicy
from school_lab.reliability_repository import EVENT_FIELDS, ReliableRepository
from school_lab.reports import AnalysisContext


DATA = Path(__file__).resolve().parents[1] / "data/lab4"


def invoke(*arguments):
    """Вход: аргументы CLI; выход: код завершения и JSON отдельного процесса."""
    result = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", "-m", "school_lab.cli", *map(str, arguments)],
        capture_output=True, timeout=30,
    )
    assert not (result.stdout and result.stderr), result.stderr
    return result.returncode, json.loads(result.stdout or result.stderr)


def test_mixed_batch_preserves_healthy_result_and_repeated_keys(temp_dir):
    """Сбой плагина не мешает успеху; повтор команды сохраняет ID и историю."""
    database = temp_dir / "mixed.sqlite3"
    code, imported = invoke("submit", DATA / "submissions.jsonl", "--db", database)
    assert code == 0 and len(imported["accepted"]) == 4
    arguments = ["run", "--db", database, "--assignments", DATA / "assignments.json",
                 "--batch", DATA / "jobs.json", "--config", DATA / "retry.json", "--plugins"]
    code, result = invoke(*arguments)
    assert code == 1 and result["rejected"] == []
    assert [job["status"] for job in result["jobs"]] == ["succeeded", "failed", "failed", "failed"]
    assert [job["error_code"] for job in result["jobs"]] == [
        None, "adapter_error", "dependency_unavailable", "invalid_source",
    ]
    assert [job["execution_attempts"] for job in result["jobs"]] == [1, 1, 3, 1]
    assert 1 <= result["peak_running"] <= 3
    assert result["diagnostics"]["attempts"] == 6
    assert result["diagnostics"]["retries"] == 2
    successful = result["jobs"][0]
    code, report = invoke("report", successful["job_id"], "--db", database)
    assert code == 0 and report["report_id"] == successful["report_id"]
    assert report["analyzer_id"] == "length"
    with ReliableRepository(database) as repository:
        events = repository.list_events()
        assert all(set(event) == set(EVENT_FIELDS) for event in events)
        assert repository.is_acknowledged(successful["job_id"])
        sources = [repository.get_submission(identifier) for identifier in imported["accepted"]]

    code, repeated = invoke(*arguments)
    assert code == 1 and repeated["jobs"] == result["jobs"]
    assert repeated["peak_running"] == 0
    assert repeated["diagnostics"] == result["diagnostics"]
    assert invoke("report", successful["job_id"], "--db", database) == (0, report)
    with ReliableRepository(database) as repository:
        assert repository.list_events() == events
        assert repository.connection.execute("SELECT count(*) FROM reports").fetchone()[0] == 1
        assert [repository.get_submission(identifier) for identifier in imported["accepted"]] == sources


def test_missing_database_is_not_created(temp_dir, capsys):
    database = temp_dir / "missing.sqlite3"
    assert main(["run", "--db", str(database), "--assignments", str(DATA / "assignments.json"),
                 "--submission", "missing", "--idempotency-key", "request"]) == 2
    captured = capsys.readouterr()
    assert not captured.out and json.loads(captured.err)["code"] == "source_unavailable"
    assert not database.exists()


@pytest.mark.parametrize("settings", [
    [], {"unknown_setting": 1}, {"max_attempts": 0}, {"max_attempts": True},
    {"base_delay_seconds": -1}, {"max_delay_seconds": float("inf")},
    {"jitter_seconds": 10 ** 400}, {"concurrency_limit": 0},
    {"queue_limit": True}, {"seed": "42"},
])
def test_invalid_retry_configuration_does_not_create_jobs(temp_dir, capsys, settings):
    database = temp_dir / "empty.sqlite3"
    with SQLiteJobRepository(database):
        pass
    config = temp_dir / "invalid.json"
    config.write_text(json.dumps(settings), encoding="utf-8")
    assert main(["run", "--db", str(database), "--assignments", str(DATA / "assignments.json"),
                 "--submission", "missing", "--idempotency-key", "request",
                 "--config", str(config)]) == 2
    captured = capsys.readouterr()
    assert not captured.out
    assert json.loads(captured.err)["code"] in {"configuration_error", "invalid_json"}
    with SQLiteJobRepository(database) as repository:
        assert repository.list_jobs() == []


@pytest.mark.parametrize("status", ["pending", "running"])
def test_old_analyze_does_not_interrupt_reliable_jobs(temp_dir, raw_submission, capsys, status):
    """Прежний CLI сохраняет активный журнал нового режима при отказе запуска."""
    database = temp_dir / "active.sqlite3"
    submission = parse_submission(raw_submission)
    context = AnalysisContext(Assignment(submission.assignment_id, "", ()))
    assignments = temp_dir / "assignments.json"
    assignments.write_text(json.dumps([{
        "assignment_id": submission.assignment_id, "allowed_template": "", "requirements": [],
    }]), encoding="utf-8")
    with ReliableRepository(database) as repository:
        repository.add_submission(submission)
        job, _ = repository.create_reliable_job(
            submission.submission_id, "length", context, "reliable", JobOptions(),
            RetryPolicy().to_dict(), "correlation",
        )
        if status == "running":
            repository.start(job.job_id)
            repository.begin_attempt(job.job_id, "1.1")
        original = repository.get_job(job.job_id)
        attempts, events = repository.list_attempts(job.job_id), repository.list_events()

    assert main(["analyze", "--db", str(database), "--assignments", str(assignments),
                 "--submission", submission.submission_id, "--idempotency-key", "legacy"]) == 2
    captured = capsys.readouterr()
    assert not captured.out and json.loads(captured.err)["code"] == "configuration_error"
    with ReliableRepository(database) as repository:
        assert repository.get_job(job.job_id) == original
        assert repository.list_attempts(job.job_id) == attempts
        assert repository.list_events() == events
        assert repository.get_job_by_key("legacy") is None
