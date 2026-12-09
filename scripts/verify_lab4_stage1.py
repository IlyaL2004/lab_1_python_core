"""Проверить надёжный пакет, журнал и повтор команды в отдельных процессах CLI."""

import argparse
import json
import platform
import subprocess
import sys
from dataclasses import asdict
from hashlib import sha256
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory

from school_lab.reliability_repository import EVENT_FIELDS, ReliableRepository


ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data/lab4"


def invoke(*arguments, expected: int = 0) -> dict:
    """Вход: аргументы CLI и ожидаемый код выхода; выход: JSON отдельного процесса."""
    completed = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", "-m", "school_lab.cli", *map(str, arguments)],
        cwd=ROOT, capture_output=True, timeout=90,
    )
    assert completed.returncode == expected, (arguments, completed.returncode, completed.stdout, completed.stderr)
    assert not completed.stderr, completed.stderr
    return json.loads(completed.stdout)


def verify(directory: Path) -> dict:
    """Вход: временная папка; выход: протокол смешанного пакета и неизменности истории."""
    database = directory / "demo.sqlite3"
    submitted = invoke("submit", DATA / "submissions.jsonl", "--db", database)
    assert len(submitted["accepted"]) == 4 and not submitted["errors"]
    with ReliableRepository(database) as repository:
        originals = {key: asdict(repository.get_submission(key)) for key in submitted["accepted"]}
    arguments = ["run", "--db", database, "--assignments", DATA / "assignments.json",
                 "--batch", DATA / "jobs.json", "--config", DATA / "retry.json", "--plugins"]
    batch = invoke(*arguments, expected=1)
    assert [job["status"] for job in batch["jobs"]] == ["succeeded", "failed", "failed", "failed"]
    assert [job["execution_attempts"] for job in batch["jobs"]] == [1, 1, 3, 1]
    assert [job["error_code"] for job in batch["jobs"]] == [None, "adapter_error", "dependency_unavailable", "invalid_source"]
    assert not batch["rejected"] and 0 < batch["peak_running"] <= 3
    job_id = batch["jobs"][0]["job_id"]
    report = invoke("report", job_id, "--db", database)
    assert report["report_id"] == batch["jobs"][0]["report_id"]
    history = invoke("status", "--db", database)
    with ReliableRepository(database) as repository:
        events = repository.list_events()
        attempts = {job["job_id"]: repository.list_attempts(job["job_id"]) for job in batch["jobs"]}
    repeated = invoke(*arguments, expected=1)
    assert repeated["jobs"] == batch["jobs"] and repeated["peak_running"] == 0
    assert repeated["diagnostics"] == batch["diagnostics"]
    assert invoke("status", "--db", database) == history
    assert invoke("report", job_id, "--db", database) == report
    with ReliableRepository(database) as repository:
        assert repository.list_events() == events
        assert all(repository.list_attempts(key) == rows for key, rows in attempts.items())
        assert all(asdict(repository.get_submission(key)) == value for key, value in originals.items())
        assert repository.is_acknowledged(job_id)
        assert repository.connection.execute("SELECT count(*) FROM reports").fetchone()[0] == 1
    assert events and all(set(event) == set(EVENT_FIELDS) for event in events)
    assert batch["diagnostics"]["attempts"] == 6
    assert batch["diagnostics"]["retries"] == 2
    return {
        "schema_version": 1, "stage": "lab4-stage1", "passed": True, "synthetic_data": True,
        "environment": {"python": sys.version, "platform": platform.platform(),
                        "school_lab": version("school-lab"), "failing_plugin": version("school-failing-plugin")},
        "config": json.loads((DATA / "retry.json").read_text(encoding="utf-8")),
        "batch": batch, "events": events, "execution_attempts": attempts,
        "repeat_preserves_jobs_and_attempts": True, "repeat_preserves_events_and_report": True,
        "accepted_submissions_unchanged": True, "canonical_reports": 1,
        "report_read_in_new_process": True, "successful_result_acknowledged": True,
        "data_sha256": {path.name: sha256(path.read_bytes()).hexdigest()
                        for path in sorted(DATA.glob("*.json*"))},
        "source_files_sha256": {path.name: sha256(path.read_bytes()).hexdigest()
                                for path in sorted((ROOT / "src/school_lab").glob("*.py"))},
    }


def main() -> None:
    """Вход: --output, папка протокола; выход: verification.json и краткий JSON stdout."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("results/lab4/stage1"))
    args = parser.parse_args()
    with TemporaryDirectory(prefix="school-lab4-stage1-") as temporary:
        result = verify(Path(temporary))
    args.output.mkdir(parents=True, exist_ok=True)
    (args.output / "verification.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
    )
    print(json.dumps({"passed": True, "jobs": 4, "attempts": 6, "retries": 2, "canonical_reports": 1}))


if __name__ == "__main__":
    main()
