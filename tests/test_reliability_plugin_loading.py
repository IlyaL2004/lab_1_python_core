"""Временная ошибка настоящего загрузчика сохраняет класс через его обёртки."""

import errno
import json
from types import SimpleNamespace

import pytest

from school_lab import plugins
from school_lab.errors import AnalysisFailure, SubmissionError
from school_lab.reliability_adapter import _reliable_process_entry, classify_failure


def plugin_failure(monkeypatch, stage, error, *, api_version=1):
    """Подменить только entry points; загрузчик и реестр остаются настоящими."""
    def factory():
        raise error

    factory.plugin_api_version = api_version

    def load():
        if stage == "load":
            raise error
        return factory

    monkeypatch.setattr(plugins, "entry_points", lambda **kwargs: [
        SimpleNamespace(name="unavailable-plugin", load=load),
    ])


def process_messages():
    """Выполнить точку входа процесса с накопителем вместо межпроцессного канала."""
    messages = []
    sender = SimpleNamespace(send=messages.append, close=lambda: None)
    submission = SimpleNamespace(submission_id="loading-check", code="value = 1\n")
    _reliable_process_entry(sender, submission, "unavailable-plugin", None,
                            SimpleNamespace(plugins=True))
    return messages


@pytest.mark.parametrize("stage", ["load", "factory"])
@pytest.mark.parametrize("error, expected_code", [
    (ConnectionError("PRIVATE-DEPENDENCY"), "dependency_unavailable"),
    (TimeoutError("PRIVATE-DEPENDENCY"), "timeout"),
    (OSError(errno.ECONNREFUSED, "PRIVATE-DEPENDENCY"), "dependency_unavailable"),
])
def test_actual_plugin_loader_preserves_transient_failure(monkeypatch, stage, error, expected_code):
    plugin_failure(monkeypatch, stage, error)
    messages = process_messages()
    assert messages == [("error", {"code": expected_code, "analyzer_version": "unknown"})]
    assert "PRIVATE-" not in json.dumps(messages)


@pytest.mark.parametrize("stage", ["load", "factory"])
@pytest.mark.parametrize("error", [
    SyntaxError("PRIVATE-SOURCE"),
    SubmissionError("schema_error", "code", "PRIVATE-SCHEMA"),
    AnalysisFailure("PRIVATE-REPORT"),
    RuntimeError("ConnectionError: PRIVATE-DEPENDENCY"),
])
def test_actual_plugin_loader_keeps_permanent_failure(monkeypatch, stage, error):
    plugin_failure(monkeypatch, stage, error)
    assert process_messages() == [("error", {"code": "invalid_report", "analyzer_version": "unknown"})]


def test_wrong_plugin_api_stays_permanent_before_unavailable_factory(monkeypatch):
    plugin_failure(monkeypatch, "factory", ConnectionError("PRIVATE-DEPENDENCY"), api_version=2)
    assert process_messages() == [("error", {"code": "invalid_report", "analyzer_version": "unknown"})]


@pytest.mark.parametrize("kind", ["empty", "self_cycle", "two_cycles", "context"])
def test_analysis_failure_without_transient_explicit_cause_is_permanent(kind):
    error = AnalysisFailure("PRIVATE-REPORT")
    if kind == "self_cycle":
        error.__cause__ = error
    elif kind == "two_cycles":
        other = AnalysisFailure("PRIVATE-OTHER")
        error.__cause__ = other
        other.__cause__ = error
    elif kind == "context":
        error.__context__ = ConnectionError("PRIVATE-DEPENDENCY")
    failure = classify_failure(error)
    assert failure.code == "invalid_report" and not failure.transient


@pytest.mark.parametrize("permanent", [
    SyntaxError("PRIVATE-SOURCE"),
    SubmissionError("schema_error", "code", "PRIVATE-SCHEMA"),
    ValueError("PRIVATE-REPORT"),
    RuntimeError("PRIVATE-ADAPTER"),
])
def test_explicit_permanent_cause_stops_unwrapping(permanent):
    permanent.__cause__ = ConnectionError("PRIVATE-DEPENDENCY")
    wrapper = AnalysisFailure("PRIVATE-WRAPPER")
    wrapper.__cause__ = permanent
    failure = classify_failure(wrapper)
    assert failure.code == "invalid_report" and not failure.transient
