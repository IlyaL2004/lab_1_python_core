"""Проверить wheel-релиз в чистом окружении вне исходного каталога."""

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import venv

from build_release import ROOT, file_hash, wheel_identity


def clean_environment() -> dict[str, str]:
    """Вход: окружение процесса. Выход: копия без путей к исходным пакетам."""
    environment = os.environ.copy()
    environment.pop("PYTHONPATH", None)
    environment.pop("PYTHONHOME", None)
    environment["PYTHONNOUSERSITE"] = "1"
    environment["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
    return environment


def execute(command: list[str], cwd: Path, *, expected: int = 0, timeout: int = 120) -> subprocess.CompletedProcess:
    """Вход: команда, cwd, ожидаемый код. Выход: завершённый процесс или ошибка."""
    completed = subprocess.run(command, cwd=cwd, env=clean_environment(), capture_output=True,
                               text=True, encoding="utf-8", errors="strict", timeout=timeout)
    if completed.returncode != expected:
        raise RuntimeError(
            f"Неожиданный код {completed.returncode}, ожидался {expected}: {command!r}\n"
            f"stdout: {completed.stdout}\nstderr: {completed.stderr}"
        )
    return completed


def invoke(python: Path, cwd: Path, arguments: list[str], *, expected: int = 0) -> dict:
    """Вход: Python wheel-окружения и аргументы CLI. Выход: JSON результата."""
    completed = execute([str(python), "-I", "-X", "utf8", "-m", "school_lab.cli", *arguments],
                        cwd, expected=expected)
    if completed.stderr:
        raise RuntimeError(f"CLI вывел ошибку вместо результата: {completed.stderr}")
    return json.loads(completed.stdout)


def verify_installed_packages(python: Path, cwd: Path) -> dict:
    """Вход: чистое окружение. Выход: пути site-packages, версии и entry points."""
    source = '''
import json
from importlib.metadata import entry_points, version
from pathlib import Path
import sys
import school_lab
import declaration_plugin
import failing_plugin
from school_lab.application import build_application
from school_lab.models import Assignment
from school_lab.parsing import parse_submission
from school_lab.reports import AnalysisContext, validate_report

prefix = Path(sys.prefix).resolve()
assert prefix != Path(sys.base_prefix).resolve()
modules = {module.__name__: str(Path(module.__file__).resolve())
           for module in (school_lab, declaration_plugin, failing_plugin)}
assert all(Path(path).is_relative_to(prefix) for path in modules.values())
assert "include-system-site-packages = false" in (prefix / "pyvenv.cfg").read_text().lower()
app = build_application(plugins=True)
submission = parse_submission(json.loads(Path("submission.json").read_text(encoding="utf-8")))
context = AnalysisContext(Assignment(submission.assignment_id, "", ()))
failures = {}
for name, expected in (("faulty-permanent", RuntimeError), ("faulty-transient", ConnectionError)):
    analyzer = app.registry.create(name)
    assert type(analyzer.plugin_api_version) is int and analyzer.plugin_api_version == 1
    try:
        analyzer.analyze(submission, context)
    except expected as error:
        assert type(error) is expected
        failures[name] = type(error).__name__
    else:
        raise AssertionError("Expected controlled plugin error")
report = app.registry.create("external-declaration").analyze(submission, context)
validate_report(report, submission, context)
print(json.dumps({"python": sys.version, "prefix": str(prefix), "modules": modules,
                  "versions": {name: version(name) for name in
                      ("school-lab", "school-declaration-plugin", "school-failing-plugin")},
                  "entry_points": sorted(point.name for point in
                      entry_points(group="school_lab.analyzers")),
                  "controlled_failures": failures, "healthy_plugin_report_valid": True}))
'''
    return json.loads(execute([str(python), "-I", "-X", "utf8", "-c", source], cwd).stdout)


def check_legacy_workflow(python: Path, cwd: Path, submission: dict) -> dict:
    """Вход: установленный CLI и сдача. Выход: проверенная постоянная история ЛР3."""
    database = str(cwd / "legacy.sqlite3")
    accepted = invoke(python, cwd, ["submit", "submissions.jsonl", "--db", database])
    assert accepted["accepted"] == [submission["submission_id"]] and not accepted["errors"]
    arguments = ["analyze", "--db", database, "--assignments", "assignments.json",
                 "--submission", submission["submission_id"], "--idempotency-key", "release-legacy",
                 "--plugins", "--analyzer", "external-declaration"]
    analyzed = invoke(python, cwd, arguments)
    job = analyzed["jobs"][0]
    assert job["status"] == "succeeded" and not analyzed["rejected"]
    report = invoke(python, cwd, ["report", job["job_id"], "--db", database])
    assert report["analyzer_id"] == "external-declaration"
    assert invoke(python, cwd, ["status", job["job_id"], "--db", database]) == job
    assert invoke(python, cwd, arguments)["jobs"] == [job]
    assert invoke(python, cwd, ["report", job["job_id"], "--db", database]) == report
    return {"job_id": job["job_id"], "report_id": report["report_id"],
            "same_report_in_new_process": True, "same_key_returns_same_job": True}


def check_reliable_workflow(python: Path, cwd: Path) -> dict:
    """Вход: установленный CLI и cwd. Выход: отказы, crash, решения и backup/restore."""
    inputs = cwd / "release_inputs"
    inputs.mkdir()
    for name in ("submissions.jsonl", "assignments.json", "jobs.json", "retry.json"):
        (inputs / name).write_bytes((ROOT / "data/lab4" / name).read_bytes())
    submissions = [json.loads(line) for line in (inputs / "submissions.jsonl").read_text(encoding="utf-8").splitlines()]
    submission = submissions[0]
    settings = json.loads((inputs / "retry.json").read_text(encoding="utf-8"))
    database = str(cwd / "reliable.sqlite3")
    accepted = invoke(python, cwd, ["submit", str(inputs / "submissions.jsonl"), "--db", database])
    assert accepted["accepted"] == [item["submission_id"] for item in submissions]
    common = ["run", "--db", database, "--assignments", str(inputs / "assignments.json"),
              "--config", str(inputs / "retry.json"), "--plugins"]
    result = invoke(python, cwd, [*common, "--batch", str(inputs / "jobs.json")], expected=1)
    assert not result["rejected"] and len(result["jobs"]) == 4
    healthy, permanent, transient, invalid = result["jobs"]
    assert healthy["status"] == "succeeded" and healthy["execution_attempts"] == 1
    assert permanent["status"] == "failed" and permanent["execution_attempts"] == 1
    assert transient["status"] == "failed" and transient["execution_attempts"] == settings["max_attempts"]
    assert invalid["status"] == "failed" and invalid["execution_attempts"] == 1
    repeated = invoke(python, cwd, [*common, "--batch", str(inputs / "jobs.json")], expected=1)
    assert repeated["jobs"] == result["jobs"]
    report_id = healthy["report_id"]
    assert invoke(python, cwd, ["decisions", "--db", database, "--report-id", report_id])["decisions"] == []
    first = invoke(python, cwd, ["decision", "--db", database, "--report-id", report_id,
                                 "--teacher-id", "teacher-1", "--outcome", "needs_clarification",
                                 "--rationale", "Explain the solution during review."])
    second = invoke(python, cwd, ["decision", "--db", database, "--report-id", report_id,
                                  "--teacher-id", "teacher-2", "--outcome", "no_issue",
                                  "--rationale", "The explanation was checked."])
    decisions = invoke(python, cwd, ["decisions", "--db", database, "--report-id", report_id])["decisions"]
    assert decisions == [first, second] and first["decision_id"] != second["decision_id"]
    feedback = invoke(python, cwd, ["feedback", "--db", database, "--report-id", report_id,
                                    "--student-id", submission["student_id"]])
    assert feedback["report"]["report_id"] == report_id
    assert [item["outcome"] for item in feedback["feedback"]] == ["needs_clarification", "no_issue"]
    assert all("teacher_id" not in item for item in feedback["feedback"])

    crashes = {}
    for point in ("before_save", "after_save"):
        key = f"release-crash-{point}"
        request = [*common, "--submission", submission["submission_id"], "--analyzer", "length",
                   "--idempotency-key", key]
        execute([str(python), "-I", "-X", "utf8", "-m", "school_lab.cli",
                 *request, "--crash-point", point], cwd, expected=86)
        history = invoke(python, cwd, ["status", "--db", database])["jobs"]
        stopped = next(job for job in history if job["idempotency_key"] == key)
        before_report = None
        if point == "after_save":
            before_report = invoke(python, cwd, ["report", stopped["job_id"], "--db", database])
        recovered = invoke(python, cwd, ["recover", "--db", database, "--config", str(inputs / "retry.json")], expected=1)
        completed = next(job for job in recovered["jobs"] if job["job_id"] == stopped["job_id"])
        assert completed["status"] == "succeeded"
        assert completed["execution_attempts"] == (2 if point == "before_save" else 1)
        report = invoke(python, cwd, ["report", completed["job_id"], "--db", database])
        if before_report is not None:
            assert before_report == report
        assert invoke(python, cwd, request)["jobs"] == [completed]
        crashes[point] = {"job_id": completed["job_id"], "report_id": report["report_id"],
                          "execution_attempts": completed["execution_attempts"],
                          "canonical_report_preserved": True}

    diagnostics = invoke(python, cwd, ["diagnostics", "--db", database, "--output", "diagnostics.json"])
    assert diagnostics == json.loads((cwd / "diagnostics.json").read_text(encoding="utf-8"))
    events = invoke(python, cwd, ["events", "--db", database, "--output", "events.jsonl"])["events"]
    saved_events = [json.loads(line) for line in (cwd / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    assert events == saved_events and events
    fields = {"correlation_id", "job_id", "attempt_no", "status", "duration_ms", "error_code", "analyzer_version"}
    assert all(set(event) == fields for event in events)
    assert submission["code"] not in json.dumps(events)
    backup_path, restored_path = str(cwd / "backup.sqlite3"), str(cwd / "restored.sqlite3")
    assert invoke(python, cwd, ["backup", "--db", database, "--output", backup_path])["integrity"] == "ok"
    assert invoke(python, cwd, ["restore", "--backup", backup_path, "--db", restored_path])["integrity"] == "ok"
    assert invoke(python, cwd, ["diagnostics", "--db", restored_path]) == diagnostics
    assert invoke(python, cwd, ["feedback", "--db", restored_path, "--report-id", report_id,
                               "--student-id", submission["student_id"]]) == feedback
    return {"mixed_plugin_jobs": result["jobs"], "repeated_batch_is_idempotent": True,
            "retry_configuration": settings,
            "input_files_sha256": {path.name: file_hash(path) for path in sorted(inputs.iterdir())},
            "analyzer_created_no_decision": True, "decisions_preserved": decisions,
            "student_feedback_verified": True, "crashes": crashes, "diagnostics": diagnostics,
            "event_count": len(events), "event_fields_verified": True,
            "backup_restore_preserves_history": True}


def check_release(dist: Path, output: Path) -> dict:
    """Вход: dist с манифестом и путь протокола. Выход: автоматический протокол.

    Устанавливает только три собранных wheel без сети, editable и system packages.
    Человеческий запуск по инструкции этим сценарием не подтверждается.
    """
    dist = dist.resolve()
    manifest = json.loads((dist / "release_manifest.json").read_text(encoding="utf-8"))
    wheel_paths = []
    expected_names = {"school-lab", "school-declaration-plugin", "school-failing-plugin"}
    if {entry["distribution"] for entry in manifest["wheels"]} != expected_names or len(manifest["wheels"]) != 3:
        raise ValueError("Манифест должен содержать основной wheel и два плагина")
    for entry in manifest["wheels"]:
        path = (dist / entry["file"]).resolve()
        if path.parent != dist or path.suffix != ".whl":
            raise ValueError("Wheel должен находиться непосредственно в каталоге dist")
        if file_hash(path) != entry["sha256"]:
            raise ValueError(f"Хеш wheel изменился: {path.name}")
        if wheel_identity(path) != (entry["distribution"], entry["version"]):
            raise ValueError(f"Метаданные wheel не совпали с манифестом: {path.name}")
        wheel_paths.append(path)
    with TemporaryDirectory(prefix="school-lab-release-") as directory:
        temporary = Path(directory).resolve()
        if temporary.is_relative_to(ROOT.resolve()):
            raise ValueError("Проверка требует временный каталог вне исходного проекта")
        environment = temporary / "venv"
        venv.EnvBuilder(with_pip=True, system_site_packages=False).create(environment)
        python = environment / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        working = temporary / "work"
        working.mkdir()
        submission = json.loads((ROOT / "data/submission.json").read_text(encoding="utf-8"))
        (working / "submission.json").write_text(json.dumps(submission), encoding="utf-8")
        (working / "submissions.jsonl").write_text(json.dumps(submission) + "\n", encoding="utf-8")
        (working / "assignments.json").write_bytes((ROOT / "data/assignments.json").read_bytes())
        install = [str(python), "-I", "-X", "utf8", "-m", "pip", "install", "--no-index", *map(str, wheel_paths)]
        execute(install, working)
        pip_check = execute([str(python), "-I", "-X", "utf8", "-m", "pip", "check"], working).stdout.strip()
        help_text = execute([str(python), "-I", "-X", "utf8", "-m", "school_lab.cli", "--help"], working).stdout
        packages = verify_installed_packages(python, working)
        for entry in manifest["wheels"]:
            assert packages["versions"][entry["distribution"]] == entry["version"]
        legacy = check_legacy_workflow(python, working, submission)
        reliable = check_reliable_workflow(python, working)
        result = {"schema_version": 1, "passed": True, "check_kind": "automatic_clean_install",
                  "human_reproduction": "pending_separate_run", "release_tag": manifest["release_tag"],
                  "wheels": manifest["wheels"], "installed": packages, "pip_check": pip_check,
                  "cli_help": help_text, "legacy_workflow": legacy, "reliable_workflow": reliable,
                  "isolation": {"editable": False, "system_site_packages": False,
                                "source_directory_is_cwd": False, "pythonpath_used": False,
                                "network_required": False, "temporary_environment_removed": True}}
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    return result


def main() -> None:
    """Вход: --dist и --output. Выход: краткий JSON и полный файл проверки."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dist", type=Path, default=ROOT / "dist")
    parser.add_argument("--output", type=Path, default=ROOT / "results/lab4/stage4/release_check.json")
    args = parser.parse_args()
    result = check_release(args.dist, args.output)
    print(json.dumps({"passed": result["passed"], "check_kind": result["check_kind"],
                      "human_reproduction": result["human_reproduction"]}, ensure_ascii=True))


if __name__ == "__main__":
    main()
