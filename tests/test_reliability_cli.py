"""Надёжный CLI: выполнение, восстановление, ручной разбор и копии SQLite."""

import json
import os
from pathlib import Path
import runpy
import sqlite3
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
from school_lab.sqlite_backup import backup_database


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


@pytest.mark.parametrize("point", ["before_save", "after_save"])
def test_real_cli_crash_and_repeated_recovery_keep_one_report(temp_dir, point):
    """Настоящая остановка процесса не дублирует отчёт при двух восстановлениях."""
    script = Path(__file__).resolve().parents[1] / "scripts/verify_lab4.py"
    result = runpy.run_path(str(script))["crash_case"](temp_dir, point)
    assert result["crash_point"] == point and result["exit_code"] == 86
    assert result["canonical_reports"] == 1 and result["acknowledged"]
    assert result["execution_attempts"] == (2 if point == "before_save" else 1)
    assert result["repeated_recovery_preserves_report"]
    database = temp_dir / (point + ".sqlite3")
    with ReliableRepository(database) as repository:
        job = repository.list_reliable_jobs()[0]
        events = repository.list_events()
        attempts = repository.list_attempts(job.job_id)
        report = repository.get_report(job.job_id)
    code, repeated = invoke("recover", "--db", database)
    assert code == 0 and repeated["peak_running"] == 0
    with ReliableRepository(database) as repository:
        assert repository.list_events() == events
        assert repository.list_attempts(job.job_id) == attempts
        assert repository.get_report(job.job_id) == report
        assert repository.is_acknowledged(job.job_id)


@pytest.mark.parametrize("command", ["recover", "diagnostics", "events"])
def test_recovery_and_diagnostics_do_not_create_missing_database(command, temp_dir, capsys):
    database = temp_dir / "missing.sqlite3"
    assert main([command, "--db", str(database)]) == 2
    captured = capsys.readouterr()
    assert not captured.out and json.loads(captured.err)["code"] == "source_unavailable"
    assert not database.exists()


@pytest.mark.parametrize("command", ["diagnostics", "events"])
def test_diagnostics_export_matches_safe_database_history(command, temp_dir, raw_submission, capsys):
    """JSON/JSONL содержит известные поля, без исходника и сырой ошибки."""
    database = temp_dir / "history.sqlite3"
    secret = "SECRET_DIAGNOSTICS_MARKER"
    raw_submission["code"] += "# " + secret + "\n"
    submission = parse_submission(raw_submission)
    context = AnalysisContext(Assignment(submission.assignment_id, "", ()))
    with ReliableRepository(database) as repository:
        repository.add_submission(submission)
        job, _ = repository.create_reliable_job(
            submission.submission_id, "length", context, "diagnostic", JobOptions(),
            RetryPolicy().to_dict(), "diagnostic-correlation",
        )
        repository.start(job.job_id)
        repository.begin_attempt(job.job_id, "1.1")
        repository.finish_attempt(job.job_id, 1, "failed", secret, 3)
        repository.finish(job.job_id, "failed", "adapter_error", "Controlled failure")
        expected = ({"events": repository.list_events()} if command == "events"
                    else repository.diagnostics())
    output = temp_dir / "export" / (command + ".jsonl" if command == "events" else command + ".json")
    assert main([command, "--db", str(database), "--output", str(output)]) == 0
    captured = capsys.readouterr()
    assert not captured.err and json.loads(captured.out) == expected
    exported = output.read_text(encoding="utf-8")
    assert secret not in captured.out and secret not in exported
    if command == "events":
        assert [json.loads(line) for line in exported.splitlines()] == expected["events"]
        assert all(set(event) == set(EVENT_FIELDS) for event in expected["events"])
    else:
        assert json.loads(exported) == expected
        assert expected["status_counts"]["failed"] == 1
        assert expected["attempts"] == 1 and expected["retries"] == 0
        assert expected["duration_ms"] == {"total": 3, "mean": 3}


@pytest.mark.parametrize("command", ["diagnostics", "events"])
@pytest.mark.parametrize("alias", ["same", "hardlink", "wal", "shm", "journal"])
def test_export_cannot_overwrite_database_or_sidecar(command, alias, temp_dir, capsys):
    """Экспорт не изменяет SQLite или её служебные пути даже через жёсткую ссылку."""
    database = temp_dir / "history.sqlite3"
    with SQLiteJobRepository(database):
        pass
    output = database
    if alias == "hardlink":
        output = temp_dir / "alias.json"
        os.link(database, output)
    elif alias != "same":
        output = Path(str(database) + "-" + alias)
    original = database.read_bytes()
    assert main([command, "--db", str(database), "--output", str(output)]) == 2
    captured = capsys.readouterr()
    assert not captured.out and json.loads(captured.err)["code"] == "configuration_error"
    assert database.read_bytes() == original
    if alias not in {"same", "hardlink"}:
        assert not output.exists()


def test_teacher_cli_keeps_decision_history_and_student_feedback(temp_dir):
    """Ручные решения разных преподавателей не изменяют отчёт или историю анализа."""
    database = temp_dir / "review.sqlite3"
    code, submitted = invoke("submit", DATA / "submissions.jsonl", "--db", database)
    assert code == 0 and len(submitted["accepted"]) == 4
    code, result = invoke(
        "run", "--db", database, "--assignments", DATA / "assignments.json",
        "--submission", "release-001", "--idempotency-key", "review-request",
    )
    assert code == 0 and result["jobs"][0]["status"] == "succeeded"
    job_id = result["jobs"][0]["job_id"]
    report_id = result["jobs"][0]["report_id"]
    code, report = invoke("report", job_id, "--db", database)
    assert code == 0 and report["report_id"] == report_id
    assert invoke("decisions", "--db", database, "--report-id", report_id) == (0, {"decisions": []})
    assert invoke("feedback", "--db", database, "--report-id", report_id,
                  "--student-id", "demo-student-001") == (0, {"report": report, "feedback": []})
    with ReliableRepository(database) as repository:
        attempts, events = repository.list_attempts(job_id), repository.list_events()

    for rationale in ("", " \t\n"):
        code, error = invoke("decision", "--db", database, "--report-id", report_id,
                             "--teacher-id", "teacher-1", "--outcome", "policy_violation",
                             "--rationale", rationale)
        assert code == 2 and error == {"code": "configuration_error"}
    assert invoke("decisions", "--db", database, "--report-id", report_id) == (0, {"decisions": []})

    decisions = []
    for teacher, outcome, rationale in (
        ("teacher-1", "needs_clarification", "Explain this section"),
        ("teacher-2", "no_issue", "Explanation accepted"),
    ):
        code, decision = invoke("decision", "--db", database, "--report-id", report_id,
                                 "--teacher-id", teacher, "--outcome", outcome, "--rationale", rationale)
        assert code == 0
        assert set(decision) == {"decision_id", "report_id", "teacher_id", "outcome", "rationale", "created_at"}
        assert decision["report_id"] == report_id and decision["teacher_id"] == teacher
        assert decision["outcome"] == outcome and decision["rationale"] == rationale
        decisions.append(decision)
    assert decisions[0]["decision_id"] != decisions[1]["decision_id"]
    assert invoke("decisions", "--db", database, "--report-id", report_id) == (0, {"decisions": decisions})
    code, own = invoke("feedback", "--db", database, "--report-id", report_id,
                       "--student-id", "demo-student-001")
    assert code == 0 and own["report"] == report
    assert own["feedback"] == [
        {"outcome": row["outcome"], "rationale": row["rationale"], "created_at": row["created_at"]}
        for row in decisions
    ]
    assert invoke("feedback", "--db", database, "--report-id", report_id,
                  "--student-id", "another-student") == (2, {"code": "not_found"})
    assert invoke("report", job_id, "--db", database) == (0, report)
    with ReliableRepository(database) as repository:
        assert repository.list_attempts(job_id) == attempts
        assert repository.list_events() == events
        assert repository.connection.execute("SELECT count(*) FROM reports").fetchone()[0] == 1


@pytest.mark.parametrize("arguments", [
    ["decision", "--report-id", "missing", "--teacher-id", "teacher-1", "--outcome", "no_issue"],
    ["decisions", "--report-id", "missing"],
    ["feedback", "--report-id", "missing", "--student-id", "student-1"],
])
def test_review_commands_do_not_create_missing_database(arguments, temp_dir, capsys):
    database = temp_dir / "missing.sqlite3"
    assert main([*arguments, "--db", str(database)]) == 2
    captured = capsys.readouterr()
    assert not captured.out and json.loads(captured.err) == {"code": "source_unavailable"}
    assert not database.exists()


@pytest.mark.parametrize("arguments", [
    ["decision", "--report-id", "missing", "--teacher-id", "teacher-1", "--outcome", "no_issue"],
    ["decisions", "--report-id", "missing"],
    ["feedback", "--report-id", "missing", "--student-id", "student-1"],
])
def test_review_commands_reject_unknown_report_without_adding_decisions(arguments, temp_dir, capsys):
    database = temp_dir / "empty.sqlite3"
    with ReliableRepository(database):
        pass
    assert main([*arguments, "--db", str(database)]) == 2
    captured = capsys.readouterr()
    assert not captured.out and json.loads(captured.err) == {"code": "not_found"}
    with ReliableRepository(database) as repository:
        assert repository.connection.execute("SELECT count(*) FROM teacher_decisions").fetchone()[0] == 0


def test_backup_includes_committed_wal_and_refuses_overwrite(temp_dir):
    source, backup = temp_dir / "source.sqlite3", temp_dir / "backup.sqlite3"
    with sqlite3.connect(source) as connection:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("CREATE TABLE example(value TEXT)")
        connection.execute("INSERT INTO example VALUES ('kept')")
        connection.commit()
        assert backup_database(source, backup)["integrity"] == "ok"
    connection.close()
    with sqlite3.connect(backup) as copied:
        assert copied.execute("SELECT value FROM example").fetchone()[0] == "kept"
    copied.close()
    previous = backup.read_bytes()
    with pytest.raises(FileExistsError):
        backup_database(source, backup)
    assert backup.read_bytes() == previous


@pytest.mark.parametrize("journal_mode", ["DELETE", "WAL"])
@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
def test_backup_refuses_source_sidecar(temp_dir, journal_mode, suffix):
    """Новая копия не занимает служебный путь, который SQLite изменит или удалит."""
    source = temp_dir / "source.sqlite3"
    with sqlite3.connect(source) as connection:
        connection.execute(f"PRAGMA journal_mode={journal_mode}")
        connection.execute("CREATE TABLE example(value TEXT)")
        connection.execute("INSERT INTO example VALUES ('kept')")
        connection.commit()
    connection.close()
    destination = Path(str(source) + suffix)
    original = source.read_bytes()
    assert not destination.exists()

    with pytest.raises(ValueError, match="служебного файла"):
        backup_database(source, destination)

    assert not destination.exists()
    assert source.read_bytes() == original
    with sqlite3.connect(source) as reopened:
        assert reopened.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        assert reopened.execute("SELECT value FROM example").fetchall() == [("kept",)]
    reopened.close()
    assert source.read_bytes() == original
    assert not destination.exists()


def test_cli_backup_restore_preserves_report_decisions_and_execution_history(temp_dir):
    """Копия и восстановленная БД читаются новым процессом без потери истории."""
    database = temp_dir / "source.sqlite3"
    backup, restored = temp_dir / "backup.sqlite3", temp_dir / "restored.sqlite3"
    code, submitted = invoke("submit", DATA / "submissions.jsonl", "--db", database)
    assert code == 0 and len(submitted["accepted"]) == 4
    code, result = invoke("run", "--db", database, "--assignments", DATA / "assignments.json",
                          "--submission", "release-001", "--idempotency-key", "backup-request")
    assert code == 0
    job_id, report_id = result["jobs"][0]["job_id"], result["jobs"][0]["report_id"]
    for teacher, outcome in (("teacher-1", "needs_clarification"), ("teacher-2", "no_issue")):
        assert invoke("decision", "--db", database, "--report-id", report_id,
                      "--teacher-id", teacher, "--outcome", outcome, "--rationale", "Reviewed")[0] == 0
    original_report = invoke("report", job_id, "--db", database)
    original_history = invoke("decisions", "--db", database, "--report-id", report_id)
    original_events = invoke("events", "--db", database)
    original_diagnostics = invoke("diagnostics", "--db", database)
    original_status = invoke("status", "--db", database)
    code, result = invoke("backup", "--db", database, "--output", backup)
    assert code == 0 and result["integrity"] == "ok"
    code, result = invoke("restore", "--backup", backup, "--db", restored)
    assert code == 0 and result["integrity"] == "ok"
    assert invoke("report", job_id, "--db", restored) == original_report
    assert invoke("decisions", "--db", restored, "--report-id", report_id) == original_history
    assert invoke("events", "--db", restored) == original_events
    assert invoke("diagnostics", "--db", restored) == original_diagnostics
    assert invoke("status", "--db", restored) == original_status
    assert invoke("feedback", "--db", restored, "--report-id", report_id,
                  "--student-id", "demo-student-001") == invoke(
                      "feedback", "--db", database, "--report-id", report_id,
                      "--student-id", "demo-student-001")
    original_backup, original_restored = backup.read_bytes(), restored.read_bytes()
    assert invoke("backup", "--db", database, "--output", backup) == (2, {"code": "source_unavailable"})
    assert invoke("restore", "--backup", backup, "--db", restored) == (2, {"code": "source_unavailable"})
    assert backup.read_bytes() == original_backup and restored.read_bytes() == original_restored


@pytest.mark.parametrize("command", ["backup", "restore"])
def test_backup_commands_reject_missing_source_without_creating_destination(command, temp_dir, capsys):
    missing, output = temp_dir / "missing.sqlite3", temp_dir / "copy.sqlite3"
    arguments = (["backup", "--db", str(missing), "--output", str(output)] if command == "backup"
                 else ["restore", "--backup", str(missing), "--db", str(output)])
    assert main(arguments) == 2
    captured = capsys.readouterr()
    assert not captured.out and json.loads(captured.err) == {"code": "source_unavailable"}
    assert not missing.exists() and not output.exists()


def test_backup_invalid_database_removes_incomplete_destination(temp_dir):
    """Ошибка чтения оставляет исходник прежним и не оставляет ложную копию."""
    source, destination = temp_dir / "invalid.sqlite3", temp_dir / "copy.sqlite3"
    source.write_bytes(b"This is not a SQLite database")
    original = source.read_bytes()
    with pytest.raises(sqlite3.DatabaseError):
        backup_database(source, destination)
    assert source.read_bytes() == original
    assert not destination.exists()
