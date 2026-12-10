"""CLI постоянных сдач, ограниченного выполнения и сохранённых отчётов."""

import argparse
import asyncio
import json
import math
import sqlite3
import sys
from dataclasses import asdict
from pathlib import Path

from .errors import AnalysisFailure, SubmissionError
from .job_benchmarking import run_job_benchmarks
from .job_executor import JobExecutor
from .job_models import JobError, JobOptions
from .job_repository import SQLiteJobRepository
from .parsing import decode_json, load_assignments, parse_submission
from .reports import AnalysisContext
from .sources import JSONLSource


def add_job_commands(commands: argparse._SubParsersAction, analyze: argparse.ArgumentParser) -> None:
    """Вход: подкоманды и прежний analyze; выход: None, добавлены аргументы ЛР3."""
    submit = commands.add_parser("submit", help="Сохранить сдачи JSONL в SQLite")
    submit.add_argument("path", type=Path)
    submit.add_argument("--db", type=Path, required=True)
    for name, description in (("status", "Прочитать историю заданий"),
                              ("report", "Прочитать сохранённый отчёт")):
        command = commands.add_parser(name, help=description)
        command.add_argument("job_id", nargs="?" if name == "status" else None)
        command.add_argument("--db", type=Path, required=True)
    analyze.add_argument("--db", type=Path, help="Включить постоянные задания ЛР3")
    analyze.add_argument("--submission", help="ID ранее сохранённой сдачи")
    analyze.add_argument("--idempotency-key", help="Ключ одного запроса анализа")
    analyze.add_argument("--batch", type=Path, help="JSON-список запросов анализа")
    analyze.add_argument("--concurrency-limit", type=int, default=3)
    analyze.add_argument("--queue-limit", type=int, default=20)
    analyze.add_argument("--timeout", type=float, default=5.0)
    analyze.add_argument("--behavior", choices=("normal", "delay", "error", "hang"), default="normal")
    analyze.add_argument("--delay", type=float, default=0.05)
    analyze.add_argument("--cpu-iterations", type=int, default=1)
    analyze.add_argument("--cancel-after", type=float, help="Отменить пакет через указанное число секунд")
    benchmark = commands.add_parser("jobs-benchmark", help="Сравнить последовательный режим, потоки и процессы")
    benchmark.add_argument("--data", type=Path, default=Path("data/lab3"))
    benchmark.add_argument("--output", type=Path, default=Path("results/lab3"))
    benchmark.add_argument("--records", type=int, default=20)
    benchmark.add_argument("--concurrency-limit", type=int, default=3)
    benchmark.add_argument("--repeats", type=int, default=3)
    benchmark.add_argument("--delay", type=float, default=0.05)
    benchmark.add_argument("--cpu-iterations", type=int, default=40)
    benchmark.add_argument("--seed", type=int, default=42)


def submit_file(repository: SQLiteJobRepository, path: Path) -> dict:
    """Вход: репозиторий и JSONL; выход: принятые ID, повторы и ошибки строк."""
    accepted, duplicate, errors = [], [], []
    with JSONLSource(path).open() as records:
        for record in records:
            try:
                if record.error is not None:
                    raise record.error
                submission = parse_submission(record.raw)
                status = repository.add_submission(submission)
                (accepted if status == "accepted" else duplicate).append(submission.submission_id)
            except (SubmissionError, JobError) as exc:
                errors.append({"line_no": record.line_no, **exc.to_dict()})
    return {"accepted": accepted, "duplicate": duplicate, "errors": errors}


def _requests(args: argparse.Namespace) -> list[dict]:
    """Вход: аргументы analyze; выход: проверенные запросы, без постановки заданий."""
    if args.path is not None:
        raise JobError("configuration_error", "С --db используйте --submission либо --batch")
    if args.batch is not None:
        if args.submission or args.idempotency_key or args.analyzers:
            raise JobError("configuration_error", "У --batch свои ID, анализаторы и ключи")
        rows = decode_json(args.batch.read_text(encoding="utf-8"))
    else:
        if not args.submission or not args.idempotency_key:
            raise JobError("configuration_error", "Нужны --submission и --idempotency-key")
        names = args.analyzers or ["length"]
        if len(names) != 1:
            raise JobError("configuration_error", "Для нескольких анализаторов используйте --batch")
        rows = [{"submission_id": args.submission, "analyzer_id": names[0],
                 "idempotency_key": args.idempotency_key}]
    if not isinstance(rows, list) or not rows:
        raise JobError("configuration_error", "Пакет должен быть непустым JSON-списком")
    if args.cancel_after is not None and (not math.isfinite(args.cancel_after) or args.cancel_after < 0):
        raise JobError("configuration_error", "cancel-after должен быть конечным и неотрицательным")
    required = {"submission_id", "analyzer_id", "idempotency_key"}
    optional = {"config_version", "timeout_seconds", "behavior", "delay_seconds", "cpu_iterations"}
    result = []
    for row in rows:
        if not isinstance(row, dict) or not required <= row.keys() or row.keys() - required - optional:
            raise JobError("configuration_error", "Некорректные поля запроса анализа")
        for name in required | ({"config_version"} & row.keys()):
            if not isinstance(row[name], str) or not row[name].strip():
                raise JobError("configuration_error", f"Поле {name} должно быть непустой строкой")
        options = JobOptions(
            timeout_seconds=row.get("timeout_seconds", args.timeout),
            behavior=row.get("behavior", args.behavior),
            delay_seconds=row.get("delay_seconds", args.delay),
            cpu_iterations=row.get("cpu_iterations", args.cpu_iterations),
            plugins=args.plugins,
        )
        result.append({**row, "config_version": row.get("config_version", args.config_version),
                       "options": options})
    return result


async def analyze_jobs(args: argparse.Namespace, repository: SQLiteJobRepository) -> dict:
    """Вход: настройки и SQLite; выход: итоговые статусы пакета и явные отказы очереди.

    Новый исполнитель помечает оставшиеся pending/running как failed/interrupted.
    Он не возобновляет старые попытки; допускается один analyze на файл БД.
    """
    requests = _requests(args)
    assignments = load_assignments(args.assignments)
    # Журнал ЛР4 восстанавливается командой recover; старый режим не прерывает его.
    connection = getattr(repository, "connection", None)
    if connection is not None and connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='reliable_jobs'"
    ).fetchone():
        if connection.execute(
            "SELECT 1 FROM reliable_jobs r JOIN jobs j ON j.job_id=r.job_id "
            "WHERE j.status IN ('pending','running') LIMIT 1"
        ).fetchone():
            raise JobError("configuration_error", "Для незавершённых заданий ЛР4 используйте recover")
    job_ids, rejected = [], []
    executor = JobExecutor(repository, concurrency_limit=args.concurrency_limit, queue_limit=args.queue_limit)
    recovered = repository.interrupt_unfinished()
    async with executor:
        for number, request in enumerate(requests, start=1):
            try:
                submission = repository.get_submission(request["submission_id"])
                if submission is None:
                    raise JobError("not_found", "Сдача не найдена; сначала выполните submit")
                assignment = assignments.get(submission.assignment_id)
                if assignment is None:
                    raise JobError("configuration_error", "У сдачи нет описания задания")
                context = AnalysisContext(assignment, config_version=request["config_version"])
                job = await executor.submit(submission.submission_id, request["analyzer_id"], context,
                                            request["idempotency_key"], request["options"])
                job_ids.append(job.job_id)
            except JobError as exc:
                rejected.append({"request_no": number, "idempotency_key": request["idempotency_key"],
                                 **exc.to_dict()})

        async def cancel_later() -> None:
            """Вход: задержка CLI и принятые ID; выход: None после отмены незавершённых."""
            await asyncio.sleep(args.cancel_after)
            for job_id in dict.fromkeys(job_ids):
                await executor.cancel(job_id)

        timer = asyncio.create_task(cancel_later()) if args.cancel_after is not None else None
        try:
            await executor.join()
        finally:
            if timer is not None:
                timer.cancel()
                outcome = (await asyncio.gather(timer, return_exceptions=True))[0]
                if isinstance(outcome, Exception):
                    raise outcome
    return {"schema_version": 1, "jobs": [repository.get_job(key).to_dict() for key in dict.fromkeys(job_ids)],
            "rejected": rejected, "interrupted_job_ids": recovered,
            "concurrency_limit": args.concurrency_limit, "queue_limit": args.queue_limit,
            "peak_running": executor.peak_running, "error_policy": "collect-errors"}


def run_job_command(args: argparse.Namespace) -> int:
    """Вход: аргументы ЛР3; выход: код 0/1/2 и JSON результата либо ошибки.

    0 — успех, 1 — ошибки отдельных записей/заданий или отмена,
    2 — ошибка запуска, файла, конфигурации или хранилища.
    """
    try:
        if args.command == "jobs-benchmark":
            result = run_job_benchmarks(
                args.data / "submissions.jsonl", args.data / "assignments.json", args.output,
                records=args.records, concurrency_limit=args.concurrency_limit, repeats=args.repeats,
                delay_seconds=args.delay, cpu_iterations=args.cpu_iterations, seed=args.seed,
            )
        else:
            if args.command in {"status", "report"} and not args.db.is_file():
                raise FileNotFoundError(f"База данных не найдена: {args.db}")
            with SQLiteJobRepository(args.db) as repository:
                if args.command == "submit":
                    result = submit_file(repository, args.path)
                elif args.command == "analyze":
                    result = asyncio.run(analyze_jobs(args, repository))
                elif args.command == "status":
                    if args.job_id is None:
                        result = {"jobs": [job.to_dict() for job in repository.list_jobs()]}
                    else:
                        job = repository.get_job(args.job_id)
                        if job is None:
                            raise JobError("not_found", "Задание не найдено")
                        result = job.to_dict()
                else:
                    job = repository.get_job(args.job_id)
                    if job is None:
                        raise JobError("not_found", "Задание не найдено")
                    report = repository.get_report(args.job_id)
                    if report is None:
                        raise JobError("report_unavailable", f"Отчёт отсутствует; статус {job.status}")
                    result = asdict(report)
        print(json.dumps(result, ensure_ascii=True, allow_nan=False))
        if args.command == "submit":
            return 1 if result["errors"] else 0
        if args.command == "analyze":
            return 1 if result["rejected"] or any(job["status"] != "succeeded" for job in result["jobs"]) else 0
        return 0
    except (JobError, SubmissionError, AnalysisFailure, OSError, UnicodeError, sqlite3.Error, ValueError) as exc:
        if isinstance(exc, (JobError, SubmissionError)):
            error = exc.to_dict()
        else:
            code = "source_unavailable" if isinstance(exc, (OSError, UnicodeError)) else (
                "storage_error" if isinstance(exc, sqlite3.Error) else "configuration_error")
            error = {"code": code, "message": str(exc)}
        print(json.dumps(error, ensure_ascii=True), file=sys.stderr)
        return 2
