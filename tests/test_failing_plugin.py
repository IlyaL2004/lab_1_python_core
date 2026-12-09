"""Проверки настоящего установленного плагина с двумя видами ошибки."""

from dataclasses import asdict
from importlib.metadata import entry_points, version

import pytest

from school_lab.application import build_application
from school_lab.models import Assignment
from school_lab.parsing import parse_submission
from school_lab.plugins import load_plugins
from school_lab.reports import AnalysisContext, validate_report
from school_lab.services import AnalyzerRegistry


@pytest.fixture(params=[
    ("faulty-permanent", "PermanentFailureAnalyzer", RuntimeError),
    ("faulty-transient", "TransientFailureAnalyzer", ConnectionError),
])
def installed_failure(request):
    """Вход: параметр теста. Выход: настоящий entry point и ожидаемая ошибка."""
    name, class_name, error_type = request.param
    points = entry_points(group="school_lab.analyzers", name=name)
    assert len(points) == 1, "Установите пакет plugins/failing перед запуском тестов"
    point = next(iter(points))
    return name, class_name, error_type, point


def test_failure_plugin_has_installed_metadata_and_valid_registry_contract(installed_failure):
    """Вход: установленный entry point. Выход: проверенные метаданные и экземпляр."""
    name, class_name, _, point = installed_failure
    assert point.dist.metadata["Name"] == "school-failing-plugin"
    assert version("school-failing-plugin") == "1.0.0"
    assert point.value == f"failing_plugin:{class_name}"
    factory = point.load()
    assert type(factory.plugin_api_version) is int and factory.plugin_api_version == 1
    registry = AnalyzerRegistry()
    registry.register(name, factory)
    analyzer = registry.create(name)
    assert analyzer.analyzer_id == name and analyzer.analyzer_version == "1.0"
    assert callable(analyzer.analyze)


def test_installed_plugin_raises_expected_error_without_mutation(installed_failure, raw_submission):
    """Вход: сдача и entry point. Выход: ожидаемый тип сбоя, исходник неизменен."""
    _, _, error_type, point = installed_failure
    submission = parse_submission(raw_submission)
    context = AnalysisContext(Assignment(submission.assignment_id, "", ()))
    original_submission, original_context = asdict(submission), asdict(context)
    analyzer = point.load()()
    for _ in range(2):
        with pytest.raises(error_type) as caught:
            analyzer.analyze(submission, context)
        assert type(caught.value) is error_type and str(caught.value)
    assert asdict(submission) == original_submission and asdict(context) == original_context


def test_failure_during_analysis_does_not_prevent_discovery_or_healthy_reports(raw_submission):
    """Вход: сдача. Выход: оба плагина найдены, исправные анализаторы работают."""
    loaded = load_plugins(AnalyzerRegistry())
    assert {"faulty-permanent", "faulty-transient", "external-declaration"} <= set(loaded)
    app = build_application(plugins=True)
    submission = parse_submission(raw_submission)
    context = AnalysisContext(Assignment(submission.assignment_id, "", ()))
    with pytest.raises(RuntimeError):
        app.registry.create("faulty-permanent").analyze(submission, context)
    for name in ("length", "external-declaration"):
        report = app.registry.create(name).analyze(submission, context)
        validate_report(report, submission, context)
        assert report.analyzer_id == name
