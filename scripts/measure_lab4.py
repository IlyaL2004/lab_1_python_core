"""Измерить фиксированный пакет с отказами без изменения его retry-политики."""

import argparse
import hashlib
import json
import platform
import sys
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter

from verify_lab4 import DATA, invoke


def main() -> None:
    """Вход: --output и минимум три повтора; выход: JSON времени, статусов и повторов."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("results/lab4/stage4/failure_measurements.json"))
    parser.add_argument("--repeats", type=int, default=3)
    args = parser.parse_args()
    if args.repeats < 3:
        parser.error("Требуется минимум три повтора")
    runs = []
    for _ in range(args.repeats):
        with TemporaryDirectory(prefix="school-lab4-measure-") as temporary:
            database = Path(temporary) / "state.sqlite3"
            invoke("submit", DATA / "submissions.jsonl", "--db", database)
            start = perf_counter()
            result = invoke("run", "--db", database, "--assignments", DATA / "assignments.json",
                            "--batch", DATA / "jobs.json", "--config", DATA / "retry.json", "--plugins", expected=1)
            seconds = perf_counter() - start
            statuses = [job["status"] for job in result["jobs"]]
            attempts = [job["execution_attempts"] for job in result["jobs"]]
            assert statuses == ["succeeded", "failed", "failed", "failed"] and attempts == [1, 1, 3, 1]
            runs.append({"wall_seconds": seconds, "throughput": len(statuses) / seconds,
                         "statuses": statuses, "execution_attempts": attempts,
                         "error_codes": [job["error_code"] for job in result["jobs"]],
                         "peak_running": result["peak_running"], "retries": result["diagnostics"]["retries"]})
    value = {"schema_version": 1, "environment": {"python": sys.version, "platform": platform.platform()},
             "model": "Four synthetic jobs: success, permanent plugin, unavailable plugin, invalid syntax",
             "measurement": "run CLI wall time including process startup, backoff and SQLite; submit excluded",
             "settings": json.loads((DATA / "retry.json").read_text(encoding="utf-8")),
             "input_sha256": {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                              for p in sorted(DATA.iterdir()) if p.suffix in {".json", ".jsonl"}},
             "runs": runs, "wall_seconds_median": median(row["wall_seconds"] for row in runs),
             "throughput_median": median(row["throughput"] for row in runs)}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"repeats": len(runs), "wall_seconds_median": value["wall_seconds_median"],
                      "throughput_median": value["throughput_median"]}))


if __name__ == "__main__":
    main()
