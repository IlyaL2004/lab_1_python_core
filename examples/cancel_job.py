"""Отменить действительно начавшийся анализ и оставить историю в SQLite."""

import argparse
import asyncio
import json
from pathlib import Path
from uuid import uuid4

from school_lab.job_adapters import ProcessAnalyzerAdapter
from school_lab.job_executor import JobExecutor
from school_lab.job_models import JobOptions
from school_lab.job_repository import SQLiteJobRepository
from school_lab.parsing import load_assignments, parse_submission
from school_lab.reports import AnalysisContext


async def demonstrate(database: Path, data: Path) -> dict:
    """Вход: отдельная БД и данные; выход: отменённый job, успешный job и отчёт."""
    with (data / "submissions.jsonl").open(encoding="utf-8") as stream:
        submission = parse_submission(json.loads(next(stream)))
    context = AnalysisContext(load_assignments(data / "assignments.json")[submission.assignment_id])
    adapter = ProcessAnalyzerAdapter()
    with SQLiteJobRepository(database) as repository:
        repository.add_submission(submission)
        repository.interrupt_unfinished()
        async with JobExecutor(repository, adapter, concurrency_limit=1) as executor:
            hanging = await executor.submit(
                submission.submission_id, "length", context, f"cancel-{uuid4()}",
                JobOptions(behavior="hang", timeout_seconds=30),
            )
            # Сигнал приходит из дочернего процесса после его запуска.
            await asyncio.wait_for(adapter.started.wait(), timeout=20)
            cancelled = await executor.cancel(hanging.job_id)
            successful = await executor.submit(
                submission.submission_id, "length", context, f"success-{uuid4()}",
            )
            await executor.join()
        assert cancelled.status == "cancelled" and cancelled.started_at is not None
        assert adapter.active_count == executor.active_count == 0
        report = repository.get_report(successful.job_id)
        assert report is not None
        return {"cancelled_job": cancelled.to_dict(),
                "successful_job": repository.get_job(successful.job_id).to_dict(),
                "report_id": report.report_id, "active_processes_after_close": adapter.active_count}


def main() -> None:
    """Вход: --db и --data командной строки; выход: JSON в stdout и история в БД."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=Path("results/lab3/cancellation.sqlite3"))
    parser.add_argument("--data", type=Path, default=Path("data/lab3"))
    args = parser.parse_args()
    print(json.dumps(asyncio.run(demonstrate(args.db, args.data)), ensure_ascii=True, indent=2))


if __name__ == "__main__":
    main()
