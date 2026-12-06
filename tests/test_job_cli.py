"""Постоянный CLI: отдельные процессы, история, идемпотентность и ошибки пакета."""

import asyncio
import json
import subprocess
import sys

import pytest

from school_lab.cli import main
from school_lab.analyzers import LengthAnalyzer
from school_lab import job_cli
from school_lab.job_executor import JobExecutor
from school_lab.job_repository import SQLiteJobRepository


@pytest.fixture
def persistent_inputs(temp_dir, raw_submission):
    """Вход: временная папка и сдача; выход: JSONL, задания и путь SQLite."""
    raw_submission["code"] = "def solve(value):\n    return value + 1\n"
    source = temp_dir / "submissions.jsonl"
    source.write_text(json.dumps(raw_submission) + "\n", encoding="utf-8")
    assignments = temp_dir / "assignments.json"
    assignments.write_text(json.dumps([{"assignment_id": raw_submission["assignment_id"],
                                       "allowed_template": "", "requirements": []}]), encoding="utf-8")
    return source, assignments, temp_dir / "state.sqlite3"


def invoke(*args):
    """Вход: CLI-аргументы; выход: код и JSON из отдельного Python-процесса."""
    completed = subprocess.run([sys.executable, "-B", "-X", "utf8", "-m", "school_lab.cli", *map(str, args)],
                               capture_output=True, timeout=30)
    assert not (completed.stdout and completed.stderr), completed.stderr
    return completed.returncode, json.loads(completed.stdout or completed.stderr)


def test_fresh_process_reads_submission_job_and_same_report(persistent_inputs, raw_submission):
    source, assignments, database = persistent_inputs
    code, imported = invoke("submit", source, "--db", database)
    assert code == 0 and imported["accepted"] == [raw_submission["submission_id"]]
    args = ["analyze", "--db", database, "--assignments", assignments,
            "--submission", raw_submission["submission_id"], "--idempotency-key", "request-1"]
    code, analyzed = invoke(*args)
    assert code == 0 and analyzed["rejected"] == []
    job = analyzed["jobs"][0]
    assert job["status"] == "succeeded" and job["attempt_no"] == 1
    code, status = invoke("status", job["job_id"], "--db", database)
    assert code == 0 and status == job
    code, report = invoke("report", job["job_id"], "--db", database)
    assert code == 0 and report["submission_hash"] == job["submission_hash"]
    assert report["config_hash"] == job["config_hash"] and report["analyzer_id"] == "length"
    code, repeated = invoke(*args)
    assert code == 0 and repeated["jobs"] == [job] and repeated["peak_running"] == 0
    assert invoke("report", job["job_id"], "--db", database) == (0, report)


def test_failed_key_is_not_retried_and_new_key_keeps_history(persistent_inputs, raw_submission):
    source, assignments, database = persistent_inputs
    assert invoke("submit", source, "--db", database)[0] == 0
    args = ["analyze", "--db", database, "--assignments", assignments,
            "--submission", raw_submission["submission_id"]]
    code, failed = invoke(*args, "--idempotency-key", "first", "--behavior", "error")
    first = failed["jobs"][0]
    assert code == 1 and first["status"] == "failed" and first["error_code"] == "adapter_error"
    code, reused = invoke(*args, "--idempotency-key", "first")
    assert code == 1 and reused["jobs"] == [first] and reused["peak_running"] == 0
    code, successful = invoke(*args, "--idempotency-key", "second")
    second = successful["jobs"][0]
    assert code == 0 and second["attempt_no"] == 2 and second["job_id"] != first["job_id"]
    code, conflict = invoke(*args, "--idempotency-key", "second", "--analyzer", "template")
    assert code == 1 and conflict["rejected"][0]["code"] == "conflict"
    code, history = invoke("status", "--db", database)
    assert code == 0 and history["jobs"] == [first, second]
    assert invoke("report", first["job_id"], "--db", database)[1]["code"] == "report_unavailable"


def test_queue_rejection_keeps_original_submission(persistent_inputs, raw_submission, temp_dir):
    source, assignments, database = persistent_inputs
    assert invoke("submit", source, "--db", database)[0] == 0
    batch = temp_dir / "jobs.json"
    batch.write_text(json.dumps([{"submission_id": raw_submission["submission_id"],
                                 "analyzer_id": "length", "idempotency_key": f"key-{i}"}
                                for i in range(3)]), encoding="utf-8")
    code, output = invoke("analyze", "--db", database, "--assignments", assignments,
                          "--batch", batch, "--concurrency-limit", "1", "--queue-limit", "1")
    assert code == 1 and len(output["jobs"]) == 1 and output["peak_running"] == 1
    assert [row["code"] for row in output["rejected"]] == ["queue_full", "queue_full"]
    with SQLiteJobRepository(database) as repository:
        assert repository.get_submission(raw_submission["submission_id"]).code == raw_submission["code"]
        assert len(repository.list_jobs()) == 1


def test_submit_partial_errors_and_immutable_version(persistent_inputs, raw_submission, capsys):
    source, _, database = persistent_inputs
    first = json.dumps(raw_submission)
    changed = json.dumps({**raw_submission, "code": "print(99)"})
    source.write_text(first + "\n{broken\n" + changed + "\n" + first + "\n", encoding="utf-8")
    assert main(["submit", str(source), "--db", str(database)]) == 1
    captured = capsys.readouterr()
    assert not captured.err
    result = json.loads(captured.out)
    assert result["accepted"] == result["duplicate"] == [raw_submission["submission_id"]]
    assert [row["line_no"] for row in result["errors"]] == [2, 3]
    assert result["errors"][1]["code"] == "conflict"
    with SQLiteJobRepository(database) as repository:
        assert repository.get_submission(raw_submission["submission_id"]).code == raw_submission["code"]


@pytest.mark.parametrize("extra", [["--concurrency-limit", "0"], ["--queue-limit", "0"],
                                   ["--timeout", "nan"], ["--cancel-after", "-1"]])
def test_invalid_execution_settings_return_json_error(persistent_inputs, raw_submission, capsys, extra):
    _, assignments, database = persistent_inputs
    args = ["analyze", "--db", str(database), "--assignments", str(assignments),
            "--submission", raw_submission["submission_id"], "--idempotency-key", "key", *extra]
    assert main(args) == 2
    captured = capsys.readouterr()
    assert captured.out == "" and json.loads(captured.err)["code"] == "configuration_error"


def test_read_commands_do_not_create_missing_database(temp_dir, capsys):
    path = temp_dir / "absent.sqlite3"
    assert main(["status", "--db", str(path)]) == 2
    assert json.loads(capsys.readouterr().err)["code"] == "source_unavailable"
    assert not path.exists()


@pytest.mark.parametrize("field", ["timeout_seconds", "delay_seconds"])
def test_batch_rejects_unrepresentable_number_as_configuration_error(
    persistent_inputs, raw_submission, temp_dir, capsys, field,
):
    """Слишком большое целое в JSON даёт ошибку настроек до постановки job."""
    _, assignments, database = persistent_inputs
    batch = temp_dir / "huge-number.json"
    batch.write_text(json.dumps([{
        "submission_id": raw_submission["submission_id"], "analyzer_id": "length",
        "idempotency_key": "huge-value", field: 10 ** 400,
    }]), encoding="utf-8")
    assert main(["analyze", "--db", str(database), "--assignments", str(assignments),
                 "--batch", str(batch)]) == 2
    captured = capsys.readouterr()
    assert not captured.out
    assert json.loads(captured.err)["code"] == "configuration_error"
    with SQLiteJobRepository(database) as repository:
        assert repository.list_jobs() == []


def test_scheduled_cancellation_write_error_is_reported(persistent_inputs, raw_submission, capsys, monkeypatch):
    """Ошибка таймера не теряется, а исполнитель закрывает работников перед выходом."""
    source, assignments, database = persistent_inputs
    assert main(["submit", str(source), "--db", str(database)]) == 0
    capsys.readouterr()
    executors = []

    def create_executor(repository, **limits):
        release = asyncio.Event()

        class Adapter:
            async def run(self, submission, analyzer_id, context, options):
                await release.wait()
                return LengthAnalyzer().analyze(submission, context)

        executor = JobExecutor(repository, Adapter(), **limits)

        async def failed_cancel(job_id):
            release.set()
            raise OSError("cancellation write failed")

        monkeypatch.setattr(executor, "cancel", failed_cancel)
        executors.append(executor)
        return executor

    monkeypatch.setattr(job_cli, "JobExecutor", create_executor)
    assert main(["analyze", "--db", str(database), "--assignments", str(assignments),
                 "--submission", raw_submission["submission_id"], "--idempotency-key", "timer-failure",
                 "--cancel-after", "0"]) == 2
    captured = capsys.readouterr()
    assert not captured.out
    assert json.loads(captured.err)["message"] == "cancellation write failed"
    assert executors[0].active_count == executors[0].pending_count == 0
