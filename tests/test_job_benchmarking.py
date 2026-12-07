"""Измерения ЛР3 на малом фиксированном наборе без требования ускорения."""

from dataclasses import asdict
import json
from pathlib import Path
from statistics import median

import pytest

from school_lab import job_benchmarking
from school_lab.job_benchmarking import BenchmarkItem, _execute_item, _run_once, run_job_benchmarks
from school_lab.job_models import JobOptions
from school_lab.models import Assignment
from school_lab.parsing import parse_submission
from school_lab.pipeline import file_sha256
from school_lab.reports import AnalysisContext


@pytest.fixture
def benchmark_inputs(temp_dir, raw_submission):
    """Вход: временная папка и JSON. Выход: пути и один вход адаптера."""
    raw_submission["code"] = "def solve(value):\n    answer = value + 1\n    return answer\n"
    submission = parse_submission(raw_submission)
    assignment = Assignment(submission.assignment_id, "", ())
    corpus = temp_dir / "corpus.jsonl"
    corpus.write_text(json.dumps(asdict(submission)) + "\n", encoding="utf-8")
    assignments = temp_dir / "assignments.json"
    assignments.write_text(json.dumps([asdict(assignment)]), encoding="utf-8")
    return corpus, assignments, BenchmarkItem(submission, "length", AnalysisContext(assignment), JobOptions())


@pytest.mark.parametrize("settings", [
    {"records": 0}, {"records": True}, {"concurrency_limit": 0},
    {"repeats": 2}, {"repeats": 3.0}, {"cpu_iterations": 0},
    {"seed": True}, {"delay_seconds": -1}, {"delay_seconds": float("nan")},
    {"delay_seconds": 10 ** 400},
])
def test_invalid_settings_precede_input_reads(temp_dir, settings):
    output = temp_dir / "out"
    with pytest.raises(ValueError):
        run_job_benchmarks(temp_dir / "missing", temp_dir / "missing", output, **settings)
    assert not output.exists()


def test_worker_ignores_only_report_identity_and_time(benchmark_inputs):
    _, _, item = benchmark_inputs
    first, second = _execute_item(item), _execute_item(item)
    assert first == second
    assert first["status"] == "succeeded"
    assert first["report"]["analyzer_id"] == "length"
    assert first["report"]["findings"]
    assert "report_id" not in first["report"] and "created_at" not in first["report"]


def test_failure_is_counted_without_losing_success(benchmark_inputs):
    _, _, successful = benchmark_inputs
    failed = BenchmarkItem(successful.submission, "length", successful.context,
                           JobOptions(behavior="error"))
    sequential, expected = _run_once([failed, successful], "sequential", 1)
    threaded, actual = _run_once([failed, successful], "threads", 2)
    assert actual == expected
    for measured in (sequential, threaded):
        assert measured["completed"] == 2
        assert measured["failed"] == measured["succeeded"] == 1
        assert len(measured["errors"]) == 1
        assert measured["throughput"] == 2 / measured["wall_seconds"]


def test_benchmark_rejects_empty_and_unknown_assignment(benchmark_inputs, temp_dir):
    corpus, assignments, _ = benchmark_inputs
    assignments.write_text("[]", encoding="utf-8")
    with pytest.raises(ValueError):
        run_job_benchmarks(corpus, assignments, temp_dir / "out", records=2)
    corpus.write_text("", encoding="utf-8")
    with pytest.raises(ValueError):
        run_job_benchmarks(corpus, assignments, temp_dir / "out", records=2)
    assert not (temp_dir / "out").exists()


def test_real_threads_and_spawn_processes_preserve_results(benchmark_inputs, temp_dir):
    """Реальные пулы закрываются; величина ускорения не ограничивается тестом."""
    corpus, assignments, _ = benchmark_inputs
    output = temp_dir / "measurements"
    result = run_job_benchmarks(corpus, assignments, output, records=2, concurrency_limit=2,
                                repeats=3, delay_seconds=0, cpu_iterations=1, seed=73)
    assert result == json.loads((output / "execution_benchmark.json").read_text(encoding="utf-8"))
    assert result["seed"] == 73 and result["records"] == result["concurrency_limit"] == 2
    assert result["environment"]["process_start_method"] == "spawn"
    assert result["corpus_sha256"] == file_sha256(corpus)
    assert result["assignments_sha256"] == file_sha256(assignments)
    assert result["source_files_sha256"]["job_benchmarking.py"] == file_sha256(Path(job_benchmarking.__file__))
    assert len(set(result["workload"]["submission_ids"])) == 2
    assert result["workload"]["generation_measured"] is False
    assert [item["concurrent"]["mode"] for item in result["comparisons"]] == ["threads", "processes"]
    for comparison in result["comparisons"]:
        assert comparison["semantic_results_equal"]
        assert comparison["sequential"]["semantic_sha256"] == comparison["concurrent"]["semantic_sha256"]
        for mode in ("sequential", "concurrent"):
            measurements = comparison[mode]
            runs = measurements["runs"]
            assert len(runs) == 3 and measurements["errors_per_run"] == [0, 0, 0]
            assert all(row["completed"] == row["succeeded"] == 2 for row in runs)
            assert all(row["report_processing_errors"] == 0 for row in runs)
            assert measurements["wall_seconds_median"] == median(row["wall_seconds"] for row in runs)
            assert measurements["throughput_median"] == median(row["throughput"] for row in runs)
            assert all(row["throughput"] == 2 / row["wall_seconds"] for row in runs)
        assert comparison["wall_speedup"] == (
            comparison["sequential"]["wall_seconds_median"] /
            comparison["concurrent"]["wall_seconds_median"]
        )
