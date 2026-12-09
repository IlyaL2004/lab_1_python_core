"""Типизированные ошибки процесса без исходного текста исключения."""

import ast
from contextlib import redirect_stderr, redirect_stdout
import errno
from dataclasses import dataclass
import os

from .application import build_application
from .errors import AnalysisFailure, SubmissionError
from .job_adapters import ProcessAnalyzerAdapter, analyze_sync
from .job_models import JobError


@dataclass(frozen=True, slots=True)
class Failure:
    """Вход: код, признак временности и безопасное описание; выход: классификация."""

    code: str
    transient: bool
    message: str


_FAILURES = {
    "dependency_unavailable": Failure("dependency_unavailable", True, "Зависимость временно недоступна"),
    "timeout": Failure("timeout", True, "Превышен тайм-аут анализа"),
    "invalid_source": Failure("invalid_source", False, "Недопустимый исходный код"),
    "invalid_submission": Failure("invalid_submission", False, "Недопустимая схема сдачи"),
    "invalid_report": Failure("invalid_report", False, "Анализатор вернул некорректный отчёт"),
    "configuration_error": Failure("configuration_error", False, "Некорректная конфигурация анализа"),
    "adapter_error": Failure("adapter_error", False, "Постоянная ошибка анализатора"),
}


class RemoteAnalysisError(Exception):
    """Ошибка дочернего процесса с известным кодом; сырой текст не передаётся."""

    def __init__(self, code: str, analyzer_version: str = "unknown") -> None:
        """Вход: код и версия. Выход: безопасное исключение с classification."""
        self.failure = _FAILURES.get(code, _FAILURES["adapter_error"])
        self.analyzer_version = analyzer_version
        super().__init__(self.failure.message)


def classify_failure(error: Exception) -> Failure:
    """Вход: исключение. Выход: permanent/transient по типу, без поиска слов в тексте."""
    if isinstance(error, RemoteAnalysisError):
        return error.failure
    if isinstance(error, TimeoutError):
        return _FAILURES["timeout"]
    if isinstance(error, ConnectionError):
        return _FAILURES["dependency_unavailable"]
    if isinstance(error, OSError) and error.errno in {
        errno.EAGAIN, errno.ETIMEDOUT, errno.ECONNRESET, errno.ECONNREFUSED,
        errno.ENETUNREACH, errno.EHOSTUNREACH,
    }:
        return _FAILURES["dependency_unavailable"]
    if isinstance(error, SyntaxError):
        return _FAILURES["invalid_source"]
    if isinstance(error, SubmissionError):
        return _FAILURES["invalid_submission"]
    if isinstance(error, AnalysisFailure):
        # Старый загрузчик и реестр сохраняют причину через `raise ... from`.
        # Разворачиваем только эти обёртки; постоянные ошибки и __context__
        # не превращаются во временные из-за более раннего сетевого сбоя.
        cause = error
        seen = set()
        while isinstance(cause, AnalysisFailure):
            if id(cause) in seen:
                return _FAILURES["invalid_report"]
            seen.add(id(cause))
            cause = cause.__cause__
        if isinstance(cause, Exception):
            failure = classify_failure(cause)
            if failure.transient:
                return failure
        return _FAILURES["invalid_report"]
    if isinstance(error, (ValueError, TypeError, JobError)):
        return _FAILURES["configuration_error"]
    return _FAILURES["adapter_error"]


def _reliable_process_entry(sender, submission, analyzer_id, context, options) -> None:
    """Вход: канал и параметры анализа. Выход: результат либо безопасный код ошибки.

    Python-вывод плагина отбрасывается без накопления в памяти; ответ идёт в канал.
    """
    version = "unknown"
    try:
        with open(os.devnull, "w", encoding="utf-8") as discarded:
            with redirect_stdout(discarded), redirect_stderr(discarded):
                if analyzer_id == "ast-features":
                    version = "1.0"
                else:
                    analyzer = build_application(plugins=options.plugins).registry.create(analyzer_id)
                    version = analyzer.analyzer_version
                sender.send(("started", {"submission_id": submission.submission_id,
                                         "analyzer_id": analyzer_id, "analyzer_version": version}))
                ast.parse(submission.code)
                sender.send(("result", analyze_sync(submission, analyzer_id, context, options)))
    except Exception as error:
        failure = classify_failure(error)
        sender.send(("error", {"code": failure.code, "analyzer_version": version}))
    finally:
        sender.close()


class ReliableProcessAdapter(ProcessAnalyzerAdapter):
    """Процессный адаптер ЛР3 с передачей классификации и версии анализатора."""

    _process_target = staticmethod(_reliable_process_entry)

    def __init__(self) -> None:
        """Вход: нет. Выход: адаптер без запущенных процессов."""
        super().__init__()
        self._versions = {}

    def _on_started(self, value: dict) -> None:
        """Вход: метаданные дочернего процесса. Выход: None; версия и событие сохранены."""
        self._versions[(value["submission_id"], value["analyzer_id"])] = value["analyzer_version"]
        super()._on_started(value)

    def version_for(self, submission_id: str, analyzer_id: str) -> str:
        """Вход: ID сдачи и анализатор. Выход: разрешённая в процессе версия либо unknown."""
        return self._versions.get((submission_id, analyzer_id), "unknown")

    def _raise_process_error(self, value: dict) -> None:
        """Вход: код и версия. Выход: RemoteAnalysisError без сырого сообщения."""
        raise RemoteAnalysisError(value["code"], value["analyzer_version"])
