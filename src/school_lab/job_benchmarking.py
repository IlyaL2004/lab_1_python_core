"""Сравнение последовательного запуска, потоков для ожидания и процессов для CPU."""

from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from contextlib import closing
from dataclasses import asdict, dataclass, replace
from hashlib import sha256
from importlib.metadata import PackageNotFoundError, version
from itertools import islice
import json
import math
import multiprocessing
from pathlib import Path
import platform
import random
from statistics import median
import sys
from time import perf_counter

from .job_adapters import analyze_sync
from .job_models import JobOptions
from .models import Submission
from .parsing import load_assignments
from .pipeline import file_sha256, iter_submissions
from .reports import AnalysisContext


@dataclass(frozen=True, slots=True)
class BenchmarkItem:
    """Один вход для одинаковых запусков.

    Вход: сдача, анализатор, контекст и параметры нагрузки.
    Выход: неизменяемый объект, передаваемый также в дочерний процесс.
    """

    submission: Submission
    analyzer_id: str
    context: AnalysisContext
    options: JobOptions


def _digest(value: object) -> str:
    """Вход: JSON-значение. Выход: SHA-256 его стабильной сериализации."""
    raw = json.dumps(value, sort_keys=True, ensure_ascii=True, allow_nan=False,
                     separators=(",", ":")).encode("ascii")
    return sha256(raw).hexdigest()


def _execute_item(item: BenchmarkItem) -> dict[str, object]:
    """Выполнить один анализ и сохранить содержательный результат.

    Вход: BenchmarkItem. Выход: succeeded с отчётом либо failed с кодом ошибки.
    Из отчёта исключаются только случайный report_id и время created_at.
    Функция находится на уровне модуля для Windows spawn.
    """
    try:
        report = analyze_sync(item.submission, item.analyzer_id, item.context, item.options)
        value = asdict(report)
        value.pop("report_id")
        value.pop("created_at")
        return {"submission_id": item.submission.submission_id,
                "status": "succeeded", "report": value}
    except Exception as error:
        return {"submission_id": item.submission.submission_id, "status": "failed",
                "error": {"code": getattr(error, "code", "adapter_error"),
                          "type": type(error).__name__, "message": str(error)}}


def _run_once(items: list[BenchmarkItem], mode: str, workers: int) -> tuple[dict, list[dict]]:
    """Измерить завершение всей фиксированной нагрузки, включая закрытие пула.

    Вход: задания, sequential/threads/processes и число workers.
    Выход: измерение и упорядоченные результаты; throughput включает ошибки.
    """
    start = perf_counter()
    if mode == "sequential":
        results = [_execute_item(item) for item in items]
    elif mode == "threads":
        with ThreadPoolExecutor(max_workers=workers) as executor:
            results = list(executor.map(_execute_item, items))
    elif mode == "processes":
        with ProcessPoolExecutor(max_workers=workers,
                                 mp_context=multiprocessing.get_context("spawn")) as executor:
            results = list(executor.map(_execute_item, items))
    else:
        raise ValueError("Неизвестная модель выполнения")
    seconds = perf_counter() - start
    failures = [{"submission_id": result["submission_id"], **result["error"]}
                for result in results if result["status"] == "failed"]
    report_processing_errors = sum(
        any(finding["kind"] == "processing_error" for finding in result["report"]["findings"])
        for result in results if result["status"] == "succeeded"
    )
    return {
        "wall_seconds": seconds,
        "throughput": len(results) / seconds if seconds else None,
        "completed": len(results),
        "succeeded": len(results) - len(failures),
        "failed": len(failures),
        "errors": failures,
        "report_processing_errors": report_processing_errors,
        "semantic_sha256": _digest(results),
    }, results


def _measure(items: list[BenchmarkItem], mode: str, workers: int,
             repeats: int) -> tuple[dict, list[dict]]:
    """Повторить нагрузку без требований к ускорению.

    Вход: задания, режим, workers и число повторов.
    Выход: исходные замеры/медианы и общий содержательный результат.
    Различие результатов между повторами вызывает AssertionError.
    """
    runs = []
    expected = None
    for _ in range(repeats):
        measurement, results = _run_once(items, mode, workers)
        if expected is None:
            expected = results
        elif results != expected:
            raise AssertionError("Результаты анализа изменились между повторами")
        runs.append(measurement)
    throughputs = [run["throughput"] for run in runs]
    return {
        "mode": mode,
        "workers": workers,
        "runs": runs,
        "wall_seconds_median": median(run["wall_seconds"] for run in runs),
        "throughput_median": median(throughputs) if all(x is not None for x in throughputs) else None,
        "errors_per_run": [run["failed"] for run in runs],
        "semantic_sha256": _digest(expected),
    }, expected


def run_job_benchmarks(
    corpus_path: Path,
    assignments_path: Path,
    output_dir: Path,
    *,
    records: int = 20,
    concurrency_limit: int = 3,
    repeats: int = 3,
    delay_seconds: float = 0.05,
    cpu_iterations: int = 40,
    seed: int = 42,
) -> dict[str, object]:
    """Сохранить сравнение ожидания в потоках и CPU-анализа в процессах.

    Вход: JSONL и задания, каталог, размер/лимит/повторы, задержка, CPU-повторы, seed.
    Выход: словарь и execution_benchmark.json с wall time, throughput и ошибками.
    Читаются первые 32 образца; синтетическая нагрузка создаётся до замеров.
    Повторы >= 3. Время включает запуск/закрытие пула и передачу данных процессам.
    Эти ограниченные по длительности нагрузки не проверяют тайм-ауты job-исполнителя.
    """
    for name, value, minimum in (("records", records, 1),
                                 ("concurrency_limit", concurrency_limit, 1),
                                 ("repeats", repeats, 3), ("cpu_iterations", cpu_iterations, 1)):
        if type(value) is not int or value < minimum:
            raise ValueError(f"{name} должен быть целым числом не меньше {minimum}")
    if type(seed) is not int:
        raise ValueError("seed должен быть целым числом")
    try:
        finite_delay = type(delay_seconds) in (int, float) and math.isfinite(delay_seconds)
    except OverflowError:
        finite_delay = False
    if not finite_delay or delay_seconds < 0:
        raise ValueError("Задержка должна быть конечным неотрицательным числом")
    assignments = load_assignments(assignments_path)
    with closing(iter_submissions(corpus_path)) as source:
        examples = list(islice(source, 32))
    if not examples:
        raise ValueError("Для нагрузки нужен хотя бы один образец")
    if any(item.assignment_id not in assignments for item in examples):
        raise ValueError("Для каждого образца требуется описание задания")

    generator = random.Random(seed)
    selected = [generator.choice(examples) for _ in range(records)]
    submissions = [replace(item, submission_id=f"job-load-{number:04d}",
                           student_id=f"job-student-{number:04d}")
                   for number, item in enumerate(selected)]
    cases = [
        ("io_delay", "length", "threads",
         JobOptions(behavior="delay", delay_seconds=delay_seconds)),
        ("cpu_ast", "ast-features", "processes",
         JobOptions(cpu_iterations=cpu_iterations)),
    ]
    comparisons = []
    for name, analyzer_id, mode, options in cases:
        items = [BenchmarkItem(item, analyzer_id, AnalysisContext(assignments[item.assignment_id]), options)
                 for item in submissions]
        sequential, before = _measure(items, "sequential", 1, repeats)
        concurrent, after = _measure(items, mode, concurrency_limit, repeats)
        if before != after:
            raise AssertionError("Конкурентный режим изменил содержимое отчётов или ошибки")
        seconds = concurrent["wall_seconds_median"]
        comparisons.append({
            "name": name, "analyzer_id": analyzer_id, "options": asdict(options),
            "sequential": sequential, "concurrent": concurrent,
            "semantic_results_equal": True,
            "wall_speedup": sequential["wall_seconds_median"] / seconds if seconds else None,
        })
    source_files = {path.name: file_sha256(path)
                    for path in sorted(Path(__file__).resolve().parent.glob("*.py"))}
    try:
        package_version = version("school-lab")
    except PackageNotFoundError:
        package_version = None
    result = {
        "schema_version": 1,
        "environment": {"python": sys.version, "implementation": platform.python_implementation(),
                        "platform": platform.platform(), "machine": platform.machine(),
                        "school_lab": package_version, "process_start_method": "spawn"},
        "seed": seed, "records": records, "concurrency_limit": concurrency_limit, "repeats": repeats,
        "corpus_sha256": file_sha256(corpus_path),
        "assignments_sha256": file_sha256(assignments_path),
        "source_files_sha256": source_files, "source_sha256": _digest(source_files),
        "workload": {"synthetic": True, "example_ids": [item.submission_id for item in examples],
                     "selected_source_ids": [item.submission_id for item in selected],
                     "submission_ids": [item.submission_id for item in submissions],
                     "sha256": _digest([asdict(item) for item in submissions]),
                     "generation_measured": False},
        "measurement": {
            "wall_time": "perf_counter; включает создание/закрытие executor и передачу данных процессам",
            "throughput": "Число завершившихся заданий, включая ошибки, делённое на wall time",
            "io_model": "Управляемая задержка перед синхронным length-анализатором",
            "cpu_model": "Повторное извлечение AST-признаков без выполнения исходного кода",
            "failure_policy": "collect-errors; провал одного анализатора сохраняется рядом с остальными результатами",
            "report_processing_errors": "Число полученных отчётов с processing_error; отдельно от исключений адаптера",
            "equality": "Все поля отчётов, кроме report_id и created_at; все ошибки и порядок результатов",
            "storage_measured": False,
            "limitations": "Фиксированная синтетическая нагрузка; ускорение зависит от размера задачи и запуска процессов",
        },
        "comparisons": comparisons,
        "artifacts": ["execution_benchmark.json"],
    }
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "execution_benchmark.json").write_text(
        json.dumps(result, ensure_ascii=False, allow_nan=False, indent=2) + "\n", encoding="utf-8",
    )
    return result
