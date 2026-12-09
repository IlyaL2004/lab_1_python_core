"""Отдельно устанавливаемые анализаторы с управляемыми ошибками выполнения."""

from school_lab.models import AnalysisReport, Submission
from school_lab.reports import AnalysisContext


class PermanentFailureAnalyzer:
    """Проверять изоляцию постоянного сбоя установленного плагина.

    Вход: конструктор без аргументов. Выход: анализатор faulty-permanent.
    Создание и регистрация успешны; ошибка возникает только при analyze.
    """

    plugin_api_version = 1
    analyzer_id = "faulty-permanent"
    analyzer_version = "1.0"

    def analyze(self, submission: Submission, context: AnalysisContext) -> AnalysisReport:
        """Вход: сдача и контекст. Выход: RuntimeError, отчёт не создаётся."""
        raise RuntimeError("Управляемая постоянная ошибка внешнего анализатора")


class TransientFailureAnalyzer:
    """Проверять ограниченные повторы временного сбоя внешнего анализатора.

    Вход: конструктор без аргументов. Выход: анализатор faulty-transient.
    Каждый вызов завершается временной ошибкой, включая повторные попытки.
    """

    plugin_api_version = 1
    analyzer_id = "faulty-transient"
    analyzer_version = "1.0"

    def analyze(self, submission: Submission, context: AnalysisContext) -> AnalysisReport:
        """Вход: сдача и контекст. Выход: ConnectionError, отчёт не создаётся."""
        raise ConnectionError("Управляемая временная недоступность внешнего анализатора")
