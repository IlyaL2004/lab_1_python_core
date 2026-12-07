"""Проверить CLI в новых процессах, rollback, отмену и неизменность истории."""

import argparse
import json
import sqlite3
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory

from school_lab.analyzers import LengthAnalyzer
from school_lab.job_models import JobOptions
from school_lab.job_repository import SQLiteJobRepository
from school_lab.parsing import load_assignments, parse_submission
from school_lab.reports import AnalysisContext


ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data" / "lab3"


def invoke(arguments: list[str], expected: int = 0) -> dict:
    """Вход: аргументы CLI и ожидаемый код; выход: JSON нового процесса либо AssertionError."""
    completed = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", "-m", "school_lab.cli", *map(str, arguments)],
        capture_output=True, cwd=ROOT, timeout=90,
    )
    assert completed.returncode == expected, (completed.returncode, completed.stdout, completed.stderr)
    assert not completed.stderr, completed.stderr
    return json.loads(completed.stdout)


def check_rollback(database: Path, submission, context) -> dict:
    """Вход: отдельная БД, сдача и контекст; выход: наблюдаемые состояния до/после rollback."""
    with SQLiteJobRepository(database) as repository:
        repository.add_submission(submission)
        job, _ = repository.create_job(submission.submission_id, "length", context, "rollback", JobOptions())
        repository.start(job.job_id)
        report = LengthAnalyzer().analyze(submission, context)
        repository.connection.executescript("""
            CREATE TRIGGER reject_success BEFORE UPDATE OF status ON jobs
            WHEN NEW.status = 'succeeded'
            BEGIN SELECT RAISE(ABORT, 'controlled storage failure'); END;
        """)
        try:
            repository.complete_success(job.job_id, report)
        except sqlite3.IntegrityError as error:
            failure = str(error)
        else:
            raise AssertionError("Ожидалась ошибка триггера после INSERT отчёта")
        after = repository.get_job(job.job_id)
        count = repository.connection.execute("SELECT count(*) FROM reports").fetchone()[0]
        assert after.status == "running" and count == 0 and repository.get_report(job.job_id) is None
        assert not repository.connection.in_transaction
        repository.connection.execute("DROP TRIGGER reject_success")
        repository.complete_success(job.job_id, report)
    reopened = invoke(["report", job.job_id, "--db", database])
    assert reopened == json.loads(json.dumps(asdict(report)))
    return {"failure": failure, "status_after_rollback": after.status,
            "reports_after_rollback": count, "final_status": "succeeded",
            "reopened_report_id": reopened["report_id"]}


def verify(directory: Path) -> dict:
    """Вход: пустой временный каталог; выход: проверенные сценарии и сохранённый отчёт."""
    database = directory / "history.sqlite3"
    submitted = invoke(["submit", DATA / "submissions.jsonl", "--db", database])
    assert len(submitted["accepted"]) == 20 and not submitted["errors"]
    common = ["analyze", "--db", database, "--assignments", DATA / "assignments.json"]
    batch = invoke([*common, "--batch", DATA / "jobs.json", "--concurrency-limit", "3", "--queue-limit", "20"])
    assert len(batch["jobs"]) == 20 and batch["peak_running"] == 3 and not batch["rejected"]
    assert all(job["status"] == "succeeded" for job in batch["jobs"])
    repeated = invoke([*common, "--batch", DATA / "jobs.json"])
    assert repeated["jobs"] == batch["jobs"]
    history = invoke(["status", "--db", database])
    assert history["jobs"] == batch["jobs"]
    saved_report = invoke(["report", batch["jobs"][0]["job_id"], "--db", database])
    one = [*common, "--submission", "lab3-001"]
    conflict = invoke([*one, "--analyzer", "template", "--idempotency-key", "demo-001"], expected=1)
    assert conflict["rejected"][0]["code"] == "conflict"
    failed = invoke([*one, "--idempotency-key", "failed", "--behavior", "error"], expected=1)["jobs"][0]
    same = invoke([*one, "--idempotency-key", "failed"], expected=1)["jobs"][0]
    retry = invoke([*one, "--idempotency-key", "retry"])["jobs"][0]
    assert failed == same and failed["error_code"] == "adapter_error"
    assert retry["status"] == "succeeded" and retry["attempt_no"] == failed["attempt_no"] + 1
    timeout = invoke([*one, "--idempotency-key", "timeout", "--behavior", "hang", "--timeout", "0.3"], expected=1)["jobs"][0]
    assert timeout["status"] == "failed" and timeout["error_code"] == "timeout"
    overflow_file = directory / "overflow.json"
    overflow_file.write_text(json.dumps([
        {"submission_id": f"lab3-{i:03d}", "analyzer_id": "length", "idempotency_key": f"queue-{i}"}
        for i in range(1, 4)
    ]), encoding="utf-8")
    overflow = invoke([*common, "--batch", overflow_file, "--queue-limit", "1"], expected=1)
    assert len(overflow["jobs"]) == 1 and len(overflow["rejected"]) == 2
    assert all(item["code"] == "queue_full" for item in overflow["rejected"])
    submissions = [parse_submission(json.loads(line)) for line in (DATA / "submissions.jsonl").read_text(encoding="utf-8").splitlines()]
    context = AnalysisContext(load_assignments(DATA / "assignments.json")[submissions[0].assignment_id])
    with SQLiteJobRepository(database) as repository:
        assert all(repository.get_submission(item.submission_id) == item for item in submissions)
        unfinished, _ = repository.create_job("lab3-001", "length", context, "interrupted", JobOptions())
        repository.start(unfinished.job_id)
    interrupted = invoke([*one, "--idempotency-key", "interrupted"], expected=1)
    assert interrupted["interrupted_job_ids"] == [unfinished.job_id]
    assert interrupted["jobs"][0]["error_code"] == "interrupted"
    cancel_db = directory / "cancel.sqlite3"
    cancelled = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", str(ROOT / "examples" / "cancel_job.py"), "--db", str(cancel_db), "--data", str(DATA)],
        capture_output=True, cwd=ROOT, timeout=40,
    )
    assert cancelled.returncode == 0 and not cancelled.stderr, cancelled.stderr
    cancel_result = json.loads(cancelled.stdout)
    after_restart = invoke(["report", cancel_result["successful_job"]["job_id"], "--db", cancel_db])
    assert after_restart["report_id"] == cancel_result["report_id"]
    assert cancel_result["cancelled_job"]["started_at"] is not None
    assert cancel_result["active_processes_after_close"] == 0
    return {
        "schema_version": 1, "passed": True, "batch": batch, "saved_report": saved_report,
        "same_key_returns_original_jobs": True, "history_read_in_new_process": True,
        "all_20_sources_unchanged": True, "conflict": conflict["rejected"],
        "failed_attempt": failed, "retry_attempt": retry, "timeout": timeout,
        "queue_overflow": overflow, "interrupted": interrupted, "cancellation": cancel_result,
        "rollback": check_rollback(directory / "rollback.sqlite3", submissions[0], context),
    }


def main() -> None:
    """Вход: --output; выход: verification.json с результатами, временные БД закрыты и удалены."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("results/lab3"))
    args = parser.parse_args()
    with TemporaryDirectory(prefix="school-lab3-verification-") as directory:
        result = verify(Path(directory))
    args.output.mkdir(parents=True, exist_ok=True)
    (args.output / "verification.json").write_text(
        json.dumps(result, ensure_ascii=False, allow_nan=False, indent=2) + "\n", encoding="utf-8",
    )
    print(json.dumps({"passed": True, "jobs": 20, "peak_running": result["batch"]["peak_running"],
                      "checks": ["idempotency", "conflict", "retry", "timeout", "queue_full",
                                 "source_immutability", "interrupted", "running_cancel", "restart", "rollback"]}))


if __name__ == "__main__":
    main()
