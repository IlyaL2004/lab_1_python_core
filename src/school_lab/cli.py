"""Импорт и анализ сдач: JSON в stdout, ошибки запуска в stderr."""
import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path

from .application import Application, build_application
from .comparison_cli import add_commands, run_command
from .errors import AnalysisFailure, SubmissionError
from .job_cli import add_job_commands, run_job_command
from .models import Assignment
from .parsing import load_assignments, require_string
from .reports import AnalysisContext
from .reliability_cli import COMMANDS, add_reliability_commands, run_reliability_command
from .sources import ImportSummary, import_file
from .timing import Measurement, timed


def create_parser() -> argparse.ArgumentParser:
    """Описать команды приёма, анализа, истории заданий и сравнения token/AST.

    Вход: без аргументов.
    Выход: ArgumentParser; обработка файлов ещё не запускается.
    """
    parser = argparse.ArgumentParser(prog="school-lab", description="Приём сдач и анализ")
    commands = parser.add_subparsers(dest="command", required=True)
    parser.set_defaults(plugins=False)
    importer = commands.add_parser("import", help="Импорт файла сдач")
    importer.add_argument("path", type=Path)
    analyze = commands.add_parser("analyze", help="Анализ JSONL либо сохранённых сдач")
    analyze.add_argument("path", type=Path, nargs="?")
    analyze.add_argument("--assignments", type=Path, required=True)
    analyze.add_argument("--analyzer", action="append", dest="analyzers")
    analyze.add_argument("--config-version", default="1")
    analyze.add_argument("--plugins", action="store_true", help="Подключить установленные плагины")
    add_commands(commands)
    add_job_commands(commands, analyze)
    add_reliability_commands(commands)
    return parser


def analyze_accepted(
    app: Application,
    summary: ImportSummary,
    assignments: dict[str, Assignment],
    analyzer_names: list[str],
    config_version: str,
) -> dict[str, object]:
    """Запустить выбранные анализаторы для принятых версий сдач.

    Вход: app — приложение; summary — итоги импорта; assignments — задания по ID;
    analyzer_names — имена анализаторов; config_version — версия настроек.
    Выход: словарь со списками reports, analysis_errors и measurements для JSON.
    Ошибка одного анализатора не мешает остальным; дубликаты повторно не анализируются.
    Измеряется каждый вызов сервиса анализа, в том числе завершившийся ошибкой.
    """
    measurements: list[Measurement] = []
    run = timed(measurements)(app.analysis.run)
    reports = []
    errors = []
    for submission_id in summary.accepted:
        value = app.repository.get(submission_id)
        if value is None:
            raise AnalysisFailure("Принятая сдача отсутствует в репозитории")
        assignment = assignments.get(value.assignment_id)
        if assignment is None:
            errors.append({
                "submission_id": submission_id,
                "code": "analysis_error",
                "message": "Задание не найдено",
            })
            continue
        context = AnalysisContext(assignment, config_version=config_version)
        for name in analyzer_names:
            try:
                report = run(submission_id, name, context)
                reports.append(asdict(report))
            except AnalysisFailure as error:
                errors.append({
                    "submission_id": submission_id,
                    "analyzer_id": name,
                    "code": "analysis_error",
                    "message": str(error),
                })
    return {
        "reports": reports,
        "analysis_errors": errors,
        "measurements": [asdict(item) for item in measurements],
    }


def main(argv: list[str] | None = None) -> int:
    """Выполнить команду приёма, анализа, сравнения или чтения истории.

    Вход: argv — список аргументов; при None используется командная строка.
    Выход: 0 при успехе, 1 при ошибках записей/анализа, 2 при ошибке источника/настроек.
    Итоги печатаются в stdout, ошибки запуска — в stderr.
    Неверные аргументы argparse завершают запуск через SystemExit(2).
    """
    parser = create_parser()
    args = parser.parse_args(argv)
    if args.command in COMMANDS:
        return run_reliability_command(args)
    if args.command in {"submit", "status", "report", "jobs-benchmark"} or (
        args.command == "analyze" and args.db is not None
    ):
        return run_job_command(args)
    if args.command == "analyze" and args.path is None:
        parser.error("Для прежнего analyze нужен путь JSONL; для заданий используйте --db")
    if args.command in {"compare", "evaluate", "benchmark"}:
        return run_command(args)
    try:
        app = build_application(plugins=args.plugins)
        assignments = {}
        if args.command == "analyze":
            require_string(args.config_version, "config_version")
            assignments = load_assignments(args.assignments)
        summary = import_file(args.path, app.submissions)
        output = summary.to_dict()
        if args.command == "analyze":
            analysis = analyze_accepted(
                app, summary, assignments,
                args.analyzers or ["length", "template"], args.config_version,
            )
            output.update(analysis)
        print(json.dumps(output, ensure_ascii=True, allow_nan=False))
        return 1 if summary.errors or output.get("analysis_errors") else 0
    except (OSError, UnicodeError, SubmissionError, AnalysisFailure) as error:
        code = "source_unavailable" if isinstance(error, (OSError, UnicodeError)) else "configuration_error"
        print(json.dumps({"code": code, "message": str(error)}, ensure_ascii=True), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
