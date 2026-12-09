"""Запуск сохранённых сдач с SQLite-журналом и ограниченными повторами."""

import argparse
import asyncio
import json
import sqlite3
import sys
from pathlib import Path

from .errors import AnalysisFailure, SubmissionError
from .job_cli import _requests
from .job_models import JobError
from .parsing import decode_json, load_assignments
from .reports import AnalysisContext


COMMANDS = {"run"}


def add_reliability_commands(commands: argparse._SubParsersAction) -> None:
    """Вход: подкоманды общего CLI; выход: None, добавлены аргументы run."""
    run = commands.add_parser("run", help="Выполнить пакет с журналом и ограниченными повторами")
    run.add_argument("--db", type=Path, required=True)
    run.add_argument("--assignments", type=Path, required=True)
    run.add_argument("--batch", type=Path)
    run.add_argument("--submission")
    run.add_argument("--idempotency-key")
    run.add_argument("--analyzer", action="append", dest="analyzers")
    run.add_argument("--config-version", default="1")
    run.add_argument("--plugins", action="store_true")
    run.add_argument("--timeout", type=float, default=5.0)
    run.add_argument("--behavior", choices=("normal", "delay", "error", "hang"), default="normal")
    run.add_argument("--delay", type=float, default=0.05)
    run.add_argument("--cpu-iterations", type=int, default=1)
    run.add_argument("--config", type=Path)
    run.set_defaults(path=None, cancel_after=None)


def load_settings(path: Path | None) -> dict:
    """Вход: необязательный JSON настроек; выход: проверенные policy, seed и лимиты."""
    from .reliability import RetryPolicy

    values = {} if path is None else decode_json(path.read_text(encoding="utf-8"))
    retry_fields = {"max_attempts", "base_delay_seconds", "max_delay_seconds", "jitter_seconds"}
    if not isinstance(values, dict) or values.keys() - retry_fields - {"seed", "concurrency_limit", "queue_limit"}:
        raise JobError("configuration_error", "Неизвестные поля настроек")
    result = {"policy": RetryPolicy(**{key: values[key] for key in retry_fields if key in values}),
              "seed": values.get("seed", 42), "concurrency_limit": values.get("concurrency_limit", 3),
              "queue_limit": values.get("queue_limit", 20)}
    for key in ("seed", "concurrency_limit", "queue_limit"):
        if type(result[key]) is not int or (key != "seed" and result[key] < 1):
            raise JobError("configuration_error", "Неверные лимиты или seed")
    return result


async def execute(args: argparse.Namespace, repository) -> dict:
    """Вход: аргументы run и репозиторий; выход: статусы, число попыток и сводка."""
    from .reliability import ReliableExecutor

    settings = load_settings(args.config)
    requests = _requests(args)
    assignments = load_assignments(args.assignments)
    rejected, job_ids = [], []
    async with ReliableExecutor(repository, **settings) as executor:
        for number, request in enumerate(requests, start=1):
            try:
                submission = repository.get_submission(request["submission_id"])
                if submission is None:
                    raise JobError("not_found", "Сначала выполните submit")
                assignment = assignments.get(submission.assignment_id)
                if assignment is None:
                    raise JobError("configuration_error", "Задание отсутствует в конфигурации")
                context = AnalysisContext(assignment, config_version=request["config_version"])
                job = await executor.submit(submission.submission_id, request["analyzer_id"], context,
                                            request["idempotency_key"], request["options"])
                job_ids.append(job.job_id)
            except JobError as error:
                rejected.append({"request_no": number, "code": error.code})
        await executor.join()
    jobs = []
    for job_id in dict.fromkeys(job_ids):
        job = repository.get_job(job_id)
        report = repository.get_report(job_id)
        jobs.append({"job_id": job_id, "status": job.status, "error_code": job.error_code,
                     "execution_attempts": len(repository.list_attempts(job_id)),
                     "report_id": report.report_id if report else None})
    return {"jobs": jobs, "rejected": rejected, "peak_running": executor.peak_running,
            "diagnostics": repository.diagnostics()}


def run_reliability_command(args: argparse.Namespace) -> int:
    """Вход: аргументы run; выход: 0/1/2 и JSON результата либо безопасный код ошибки.

    0 — все задания успешны; 1 — отказ отдельного задания; 2 — ошибка запуска.
    Исключения плагинов и ОС не печатаются: они могут содержать исходник или секрет.
    """
    from .reliability_repository import ReliableRepository

    try:
        if not args.db.is_file():
            raise FileNotFoundError("База не найдена; сначала выполните submit")
        with ReliableRepository(args.db) as repository:
            result = asyncio.run(execute(args, repository))
        print(json.dumps(result, ensure_ascii=True, allow_nan=False))
        return int(bool(result["rejected"]) or any(job["status"] != "succeeded" for job in result["jobs"]))
    except (JobError, SubmissionError, AnalysisFailure, OSError, sqlite3.Error, ValueError, TypeError) as error:
        code = error.code if isinstance(error, (JobError, SubmissionError)) else (
            "storage_error" if isinstance(error, sqlite3.Error) else
            "source_unavailable" if isinstance(error, OSError) else "configuration_error")
        print(json.dumps({"code": code}, ensure_ascii=True), file=sys.stderr)
        return 2
