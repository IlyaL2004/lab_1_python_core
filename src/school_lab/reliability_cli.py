"""Надёжное выполнение, ручной разбор и резервное копирование SQLite."""

import argparse
import asyncio
import json
import multiprocessing
import os
import sqlite3
import sys
from dataclasses import asdict
from pathlib import Path

from .errors import AnalysisFailure, SubmissionError
from .job_cli import _requests
from .job_models import JobError
from .parsing import decode_json, load_assignments
from .reports import AnalysisContext
from .sqlite_backup import backup_database


COMMANDS = {"run", "recover", "diagnostics", "events", "decision", "decisions", "feedback", "backup", "restore"}


def add_reliability_commands(commands: argparse._SubParsersAction) -> None:
    """Вход: подкоманды общего CLI; выход: None, добавлены команды ЛР4."""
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
    run.add_argument("--crash-point", choices=("before_save", "after_save"),
                     help="Учебная остановка процесса с кодом 86 в указанной точке")
    run.set_defaults(path=None, cancel_after=None)
    recover = commands.add_parser("recover", help="Продолжить незавершённые задания из SQLite")
    recover.add_argument("--db", type=Path, required=True)
    recover.add_argument("--config", type=Path)
    for name in ("diagnostics", "events"):
        command = commands.add_parser(name, help="Прочитать обезличенную диагностику")
        command.add_argument("--db", type=Path, required=True)
        command.add_argument("--output", type=Path)
    decision = commands.add_parser("decision", help="Сохранить отдельное решение преподавателя")
    decision.add_argument("--db", type=Path, required=True)
    decision.add_argument("--report-id", required=True)
    decision.add_argument("--teacher-id", required=True)
    decision.add_argument("--outcome", choices=("no_issue", "needs_clarification", "policy_violation"), required=True)
    decision.add_argument("--rationale", default="")
    for name in ("decisions", "feedback"):
        command = commands.add_parser(name, help="Прочитать историю решений или обратную связь")
        command.add_argument("--db", type=Path, required=True)
        command.add_argument("--report-id", required=True)
        if name == "feedback":
            command.add_argument("--student-id", required=True)
    backup = commands.add_parser("backup", help="Создать новую согласованную копию SQLite")
    backup.add_argument("--db", type=Path, required=True)
    backup.add_argument("--output", type=Path, required=True)
    restore = commands.add_parser("restore", help="Восстановить SQLite в новый файл")
    restore.add_argument("--backup", type=Path, required=True)
    restore.add_argument("--db", type=Path, required=True)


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
    """Вход: run/recover и репозиторий; выход: статусы без исходников и текста ошибок."""
    from .reliability import ReliableExecutor

    settings = load_settings(args.config)

    def crash(point: str, job_id: str) -> None:
        """Вход: граница сохранения и ID; выход: None либо учебное завершение процесса."""
        if point == getattr(args, "crash_point", None):
            # Учебный crash не оставляет дочерние анализаторы без владельца.
            children = multiprocessing.active_children()
            for child in children:
                if child.is_alive():
                    child.terminate()
            for child in children:
                child.join(timeout=2)
                if child.is_alive():
                    child.kill()
                    child.join()
            os._exit(86)

    requests = _requests(args) if args.command == "run" else []
    assignments = load_assignments(args.assignments) if args.command == "run" else {}
    rejected, job_ids = [], []
    async with ReliableExecutor(repository, **settings, crash_hook=crash) as executor:
        if args.command == "recover":
            job_ids = [job.job_id for job in await executor.resume()]
        else:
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
    """Вход: аргументы команд ЛР4; выход: 0/1/2 и JSON результата.

    0 — все задания успешны; 1 — отказ отдельного задания; 2 — ошибка запуска.
    Исключения плагинов и ОС не печатаются: они могут содержать исходник или секрет.
    """
    from .reliability_repository import ReliableRepository
    from .review import ReviewService

    try:
        if args.command in {"diagnostics", "events"} and args.output is not None:
            destination = args.output.resolve()
            database = args.db.resolve()
            protected = [database, *(Path(str(database) + suffix) for suffix in ("-wal", "-shm", "-journal"))]
            if any(destination == path or (destination.exists() and path.exists() and destination.samefile(path))
                   for path in protected):
                raise JobError("configuration_error", "Диагностику нельзя записывать вместо базы или её журнала")
        if args.command in {"backup", "restore"}:
            result = backup_database(args.db, args.output) if args.command == "backup" else backup_database(args.backup, args.db)
        else:
            if not args.db.is_file():
                raise FileNotFoundError("База не найдена; сначала выполните submit")
            with ReliableRepository(args.db) as repository:
                review = ReviewService(repository)
                if args.command in {"run", "recover"}:
                    result = asyncio.run(execute(args, repository))
                elif args.command == "diagnostics":
                    result = repository.diagnostics()
                elif args.command == "events":
                    result = {"events": repository.list_events()}
                elif args.command == "decision":
                    result = asdict(review.add_decision(args.report_id, args.teacher_id, args.outcome, args.rationale))
                elif args.command == "decisions":
                    result = {"decisions": [asdict(item) for item in review.list_decisions(args.report_id)]}
                else:
                    result = review.student_view(args.report_id, args.student_id)
        output = getattr(args, "output", None)
        if output is not None and args.command in {"diagnostics", "events"}:
            output.parent.mkdir(parents=True, exist_ok=True)
            text = ("".join(json.dumps(row, ensure_ascii=True, allow_nan=False) + "\n" for row in result["events"])
                    if args.command == "events" else json.dumps(result, ensure_ascii=True, allow_nan=False, indent=2) + "\n")
            output.write_text(text, encoding="utf-8")
        print(json.dumps(result, ensure_ascii=True, allow_nan=False))
        if args.command in {"run", "recover"}:
            return int(bool(result["rejected"]) or any(job["status"] != "succeeded" for job in result["jobs"]))
        return 0
    except (JobError, SubmissionError, AnalysisFailure, OSError, sqlite3.Error, ValueError, TypeError) as error:
        code = error.code if isinstance(error, (JobError, SubmissionError)) else (
            "storage_error" if isinstance(error, sqlite3.Error) else
            "source_unavailable" if isinstance(error, OSError) else "configuration_error")
        print(json.dumps({"code": code}, ensure_ascii=True), file=sys.stderr)
        return 2
