"""Проверить выполнение, восстановление, ручной разбор и резервную копию SQLite."""

import argparse
import json
import platform
import sqlite3
import subprocess
import sys
from contextlib import closing
from hashlib import sha256
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data/lab4"


def invoke(*arguments, expected: int = 0) -> dict:
    """Вход: CLI-аргументы и код выхода; выход: JSON отдельного процесса."""
    completed = subprocess.run([sys.executable, "-B", "-X", "utf8", "-m", "school_lab.cli", *map(str, arguments)],
                               cwd=ROOT, capture_output=True, timeout=90)
    assert completed.returncode == expected, (arguments, completed.returncode, completed.stdout, completed.stderr)
    if expected == 86:
        assert not completed.stdout and not completed.stderr
        return {}
    assert not (completed.stdout and completed.stderr), completed.stderr
    return json.loads(completed.stdout or completed.stderr)


def crash_case(directory: Path, point: str) -> dict:
    """Вход: временная папка и точка crash; выход: наблюдаемая история и единственный отчёт."""
    database = directory / (point + ".sqlite3")
    invoke("submit", DATA / "submissions.jsonl", "--db", database)
    arguments = ["run", "--db", database, "--assignments", DATA / "assignments.json",
                 "--submission", "release-001", "--idempotency-key", "crash-demo",
                 "--config", DATA / "retry.json"]
    invoke(*arguments, "--crash-point", point, expected=86)
    before = invoke("status", "--db", database)["jobs"][0]
    with closing(sqlite3.connect(database)) as connection:
        before_reports = connection.execute("SELECT count(*) FROM reports").fetchone()[0]
    assert before["status"] == ("running" if point == "before_save" else "succeeded")
    assert before_reports == (0 if point == "before_save" else 1)
    if point == "before_save":
        # Старый analyze не должен затереть журнал восстановления ЛР4.
        rejected = invoke("analyze", "--db", database, "--assignments", DATA / "assignments.json",
                          "--submission", "release-001", "--idempotency-key", "legacy", expected=2)
        assert rejected["code"] == "configuration_error"
    recovered = invoke("recover", "--db", database)
    report = invoke("report", before["job_id"], "--db", database)
    invoke("recover", "--db", database)
    same_report = invoke("report", before["job_id"], "--db", database)
    assert same_report == report
    with closing(sqlite3.connect(database)) as connection:
        reports = connection.execute("SELECT count(*) FROM reports").fetchone()[0]
        attempts = connection.execute("SELECT count(*) FROM execution_attempts").fetchone()[0]
        ack = connection.execute("SELECT acknowledged FROM reliable_jobs").fetchone()[0]
    assert reports == ack == 1
    assert attempts == (2 if point == "before_save" else 1)
    assert all(job["status"] == "succeeded" for job in recovered["jobs"])
    return {"crash_point": point, "exit_code": 86, "status_before_recovery": before["status"],
            "reports_before_recovery": before_reports, "execution_attempts": attempts,
            "canonical_reports": reports, "acknowledged": True,
            "repeated_recovery_preserves_report": True}


def verify(directory: Path) -> dict:
    """Вход: временная папка; выход: протокол полного сценария, включая backup/restore."""
    database = directory / "demo.sqlite3"
    submitted = invoke("submit", DATA / "submissions.jsonl", "--db", database)
    assert len(submitted["accepted"]) == 4 and not submitted["errors"]
    args = ["run", "--db", database, "--assignments", DATA / "assignments.json",
            "--batch", DATA / "jobs.json", "--config", DATA / "retry.json", "--plugins"]
    started = perf_counter()
    batch = invoke(*args, expected=1)
    elapsed = perf_counter() - started
    assert [job["status"] for job in batch["jobs"]] == ["succeeded", "failed", "failed", "failed"]
    assert [job["execution_attempts"] for job in batch["jobs"]] == [1, 1, 3, 1]
    assert [job["error_code"] for job in batch["jobs"]] == [None, "adapter_error", "dependency_unavailable", "invalid_source"]
    assert not batch["rejected"] and 0 < batch["peak_running"] <= 3
    repeated = invoke(*args, expected=1)
    assert repeated["jobs"] == batch["jobs"] and repeated["peak_running"] == 0
    report = invoke("report", batch["jobs"][0]["job_id"], "--db", database)
    events_path = directory / "events.jsonl"
    events = invoke("events", "--db", database, "--output", events_path)["events"]
    assert [json.loads(line) for line in events_path.read_text(encoding="utf-8").splitlines()] == events
    fields = {"correlation_id", "job_id", "attempt_no", "status", "duration_ms", "error_code", "analyzer_version"}
    assert events and all(set(row) == fields for row in events)
    diagnostics_path = directory / "diagnostics.json"
    diagnostics = invoke("diagnostics", "--db", database, "--output", diagnostics_path)
    assert json.loads(diagnostics_path.read_text(encoding="utf-8")) == diagnostics == batch["diagnostics"]
    assert diagnostics["attempts"] == 6 and diagnostics["retries"] == 2
    assert diagnostics["status_counts"] == {"pending": 0, "running": 0, "succeeded": 1, "failed": 3, "cancelled": 0}
    recovered = invoke("recover", "--db", database, expected=1)
    assert recovered["jobs"] == batch["jobs"] and recovered["peak_running"] == 0
    assert invoke("events", "--db", database)["events"] == events
    assert invoke("report", batch["jobs"][0]["job_id"], "--db", database) == report
    report_id = report["report_id"]
    assert invoke("decisions", "--db", database, "--report-id", report_id)["decisions"] == []
    invalid = invoke("decision", "--db", database, "--report-id", report_id, "--teacher-id", "teacher-1",
                     "--outcome", "policy_violation", "--rationale", "  ", expected=2)
    assert invalid["code"] == "configuration_error"
    assert invoke("decisions", "--db", database, "--report-id", report_id)["decisions"] == []
    decisions = []
    for teacher, outcome, rationale in (("teacher-1", "needs_clarification", "Explain the generator."),
                                        ("teacher-2", "no_issue", "Explanation reviewed.")):
        decisions.append(invoke("decision", "--db", database, "--report-id", report_id,
                                "--teacher-id", teacher, "--outcome", outcome, "--rationale", rationale))
    history = invoke("decisions", "--db", database, "--report-id", report_id)["decisions"]
    assert history == decisions and decisions[0]["decision_id"] != decisions[1]["decision_id"]
    assert invoke("report", batch["jobs"][0]["job_id"], "--db", database) == report
    feedback = invoke("feedback", "--db", database, "--report-id", report_id, "--student-id", "demo-student-001")
    assert feedback["report"] == report and len(feedback["feedback"]) == 2
    assert feedback["feedback"] == [{key: item[key] for key in ("outcome", "rationale", "created_at")}
                                   for item in decisions]
    assert invoke("feedback", "--db", database, "--report-id", report_id,
                  "--student-id", "another-student", expected=2)["code"] == "not_found"
    invoke("recover", "--db", database, expected=1)
    assert invoke("decisions", "--db", database, "--report-id", report_id)["decisions"] == history
    backup = directory / "backup.sqlite3"
    restored = directory / "restored.sqlite3"
    assert invoke("backup", "--db", database, "--output", backup)["integrity"] == "ok"
    assert invoke("restore", "--backup", backup, "--db", restored)["integrity"] == "ok"
    assert invoke("report", batch["jobs"][0]["job_id"], "--db", restored) == report
    assert invoke("decisions", "--db", restored, "--report-id", report_id)["decisions"] == history
    assert invoke("feedback", "--db", restored, "--report-id", report_id,
                  "--student-id", "demo-student-001") == feedback
    assert invoke("events", "--db", restored)["events"] == events
    assert invoke("diagnostics", "--db", restored) == diagnostics
    assert invoke("backup", "--db", database, "--output", backup, expected=2)["code"] == "source_unavailable"
    return {
        "schema_version": 1, "stage": "lab4-stage4", "passed": True, "synthetic_data": True,
        "environment": {"python": sys.version, "platform": platform.platform(),
                        "school_lab": version("school-lab"), "failing_plugin": version("school-failing-plugin")},
        "config": json.loads((DATA / "retry.json").read_text(encoding="utf-8")),
        "batch": batch, "batch_wall_seconds": elapsed, "repeat_preserves_jobs": True,
        "recovery_preserves_terminal_jobs": True, "diagnostic_exports_match_stdout": True,
        "analyzer_does_not_create_decisions": True, "empty_violation_rationale_rejected": True,
        "teacher_history": history, "student_feedback": feedback["feedback"],
        "report_unchanged_by_decisions": True, "student_owner_check": True,
        "recovery_preserves_teacher_history": True,
        "backup_restore_preserves_report_and_decisions": True,
        "backup_restore_preserves_feedback_and_journal": True,
        "existing_backup_not_overwritten": True,
        "events": events, "diagnostics": diagnostics,
        "crashes": [crash_case(directory, point) for point in ("before_save", "after_save")],
        "data_sha256": {path.name: sha256(path.read_bytes()).hexdigest()
                        for path in sorted(DATA.glob("*.json*"))},
        "source_files_sha256": {path.name: sha256(path.read_bytes()).hexdigest()
                                for path in sorted((ROOT / "src/school_lab").glob("*.py"))},
    }


def main() -> None:
    """Вход: --output, папка протокола; выход: verification.json и краткий JSON stdout."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("results/lab4/stage4"))
    args = parser.parse_args()
    with TemporaryDirectory(prefix="school-lab4-verification-") as temporary:
        result = verify(Path(temporary))
    args.output.mkdir(parents=True, exist_ok=True)
    (args.output / "verification.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
    )
    print(json.dumps({"passed": True, "jobs": 4, "crashes": 2, "teacher_decisions": 2,
                      "backup_restore": True}))


if __name__ == "__main__":
    main()

