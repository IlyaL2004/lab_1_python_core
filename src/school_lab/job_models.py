"""Неизменяемые параметры и состояния одного запуска анализа."""

import math
from dataclasses import asdict, dataclass
from typing import Literal

from .reports import AnalysisContext

JobStatus = Literal["pending", "running", "succeeded", "failed", "cancelled"]
TERMINAL_STATUSES = frozenset({"succeeded", "failed", "cancelled"})


class JobError(Exception):
    """Ошибка запроса задания. Вход: код и сообщение; выход: исключение."""

    def __init__(self, code: str, message: str) -> None:
        """Вход: машинный код и описание; выход: инициализированная ошибка."""
        super().__init__(message)
        self.code = code
        self.message = message

    def to_dict(self) -> dict[str, str]:
        """Вход: текущая ошибка; выход: JSON-совместимые code и message."""
        return {"code": self.code, "message": self.message}


class QueueFullError(JobError):
    """Отказ постановки при заполнении очереди; исходная сдача сохраняется."""

    def __init__(self) -> None:
        """Вход: нет; выход: ошибка с кодом queue_full."""
        super().__init__("queue_full", "Очередь заданий заполнена")


@dataclass(frozen=True, slots=True)
class JobOptions:
    """Параметры исполнения, отдельно от смысловой конфигурации анализатора.

    Вход: тайм-аут, поведение тестового адаптера, задержка, число CPU-повторов,
    разрешение плагинов. Выход: проверенные неизменяемые параметры.
    """

    timeout_seconds: float = 5.0
    behavior: Literal["normal", "delay", "error", "hang"] = "normal"
    delay_seconds: float = 0.05
    cpu_iterations: int = 1
    plugins: bool = False

    def __post_init__(self) -> None:
        """Вход: поля настроек; выход: None либо JobError при неверном значении."""
        for name, value, positive in (
            ("timeout_seconds", self.timeout_seconds, True),
            ("delay_seconds", self.delay_seconds, False),
        ):
            try:
                finite = type(value) in (int, float) and math.isfinite(value)
            except OverflowError:
                finite = False
            if not finite or value < 0 or (positive and value == 0):
                raise JobError("configuration_error", f"Некорректный параметр {name}")
        if self.behavior not in ("normal", "delay", "error", "hang"):
            raise JobError("configuration_error", "Неизвестное поведение адаптера")
        if type(self.cpu_iterations) is not int or self.cpu_iterations < 1:
            raise JobError("configuration_error", "cpu_iterations должен быть положительным целым")
        if type(self.plugins) is not bool:
            raise JobError("configuration_error", "plugins должен быть bool")


@dataclass(frozen=True, slots=True)
class AnalysisJob:
    """Сохранённая попытка анализа конкретной версии сдачи.

    Вход: ID/хеши, статус, номер попытки, ключ идемпотентности, UTC-время,
    контекст и параметры. Выход: неизменяемая запись состояния задания.
    """

    job_id: str
    submission_id: str
    submission_hash: str
    analyzer_id: str
    config_hash: str
    status: JobStatus
    attempt_no: int
    idempotency_key: str
    created_at: str
    updated_at: str
    context: AnalysisContext
    options: JobOptions
    started_at: str | None = None
    finished_at: str | None = None
    error_code: str | None = None
    error_message: str | None = None

    def to_dict(self) -> dict[str, object]:
        """Вход: текущая попытка; выход: новый словарь всех полей для JSON."""
        return asdict(self)
