"""Синхронный анализ и его отменяемый адаптер с отдельным процессом."""

import asyncio
import multiprocessing
import time
from typing import Protocol

from .application import build_application
from .errors import AnalysisFailure
from .features import prepare_submission
from .job_models import JobOptions
from .models import AnalysisReport, Evidence, Finding, Submission
from .reports import AnalysisContext, make_report, validate_report
from .similarity_models import SimilarityConfig


class JobAdapter(Protocol):
    """Вход run: сдача, анализатор, контекст и настройки; выход: AnalysisReport."""

    async def run(
        self, submission: Submission, analyzer_id: str,
        context: AnalysisContext, options: JobOptions,
    ) -> AnalysisReport:
        """Выполнить анализ; отмена передаётся вызывающему коду как CancelledError."""
        ...


def analyze_sync(
    submission: Submission, analyzer_id: str,
    context: AnalysisContext, options: JobOptions,
) -> AnalysisReport:
    """Адаптировать прежний синхронный анализ и управляемую тестовую нагрузку.

    Вход: сдача, имя анализатора, контекст, задержка/ошибка/зависание в options.
    Выход: проверенный AnalysisReport; ошибка адаптера передаётся исключением.
    ast-features повторяет извлечение AST-признаков cpu_iterations раз, сохраняя
    смысл последнего результата. Исходный код сдачи никогда не исполняется.
    Режим hang предназначен для отдельного процесса, который можно завершить.
    """
    if options.behavior == "delay":
        time.sleep(options.delay_seconds)
    elif options.behavior == "error":
        raise RuntimeError("Управляемая ошибка адаптера")
    elif options.behavior == "hang":
        while True:
            time.sleep(3600)

    if analyzer_id == "ast-features":
        config = SimilarityConfig(method="ast", config_version=context.config_version)
        for _ in range(options.cpu_iterations):
            prepared = prepare_submission(submission, context.assignment, config)
        evidence = tuple(
            Evidence(submission.submission_id, "code", item.start_line, item.end_line)
            for item in prepared.occurrences[:5]
        )
        explanation = (
            f"AST-признаки: {len(prepared.features)}; "
            f"вхождения: {len(prepared.occurrences)}; статус: {prepared.status}."
        )
        if prepared.reason:
            explanation += " " + prepared.reason
        finding = Finding(
            "rubric_feedback" if prepared.status == "ok" else "processing_error",
            None, evidence, explanation,
        )
        return make_report(submission, context, analyzer_id, "1.0", (finding,))

    analyzer = build_application(plugins=options.plugins).registry.create(analyzer_id)
    report = analyzer.analyze(submission, context)
    validate_report(report, submission, context)
    if report.analyzer_id != analyzer.analyzer_id or report.analyzer_version != analyzer.analyzer_version:
        raise AnalysisFailure("Отчёт не соответствует вызванному анализатору")
    return report


def _process_entry(sender, submission, analyzer_id, context, options) -> None:
    """Вход: канал и аргументы analyze_sync. Выход: None; сообщение в канал."""
    try:
        sender.send(("started", None))
        sender.send(("result", analyze_sync(submission, analyzer_id, context, options)))
    except Exception as error:
        sender.send(("error", f"{type(error).__name__}: {error}"))
    finally:
        sender.close()


class ProcessAnalyzerAdapter:
    """Запускает синхронный анализ в отдельном управляемом процессе.

    Вход: конструктор без аргументов. Выход: адаптер для JobExecutor.
    started сигнализирует о входе первого дочернего процесса в анализ;
    active_count показывает число ещё не освобождённых процессов.
    """

    _process_target = staticmethod(_process_entry)

    def __init__(self) -> None:
        """Вход: нет. Выход: None; создан контекст spawn без запуска процессов."""
        self._context = multiprocessing.get_context("spawn")
        self._processes = set()
        self.started = asyncio.Event()

    @property
    def active_count(self) -> int:
        """Вход: нет. Выход: число процессов, которыми владеет адаптер."""
        return len(self._processes)

    def _on_started(self, value) -> None:
        """Вход: сообщение процесса. Выход: None; отмечено начало анализа."""
        self.started.set()

    def _raise_process_error(self, value) -> None:
        """Вход: сообщение ошибки. Выход: исключение RuntimeError."""
        raise RuntimeError(value)

    async def run(
        self, submission: Submission, analyzer_id: str,
        context: AnalysisContext, options: JobOptions,
    ) -> AnalysisReport:
        """Выполнить синхронный анализ вне event loop.

        Вход: сдача, имя анализатора, контекст и операционные настройки.
        Выход: AnalysisReport; сбой процесса вызывает RuntimeError.
        При тайм-ауте/отмене вызывающий код отменяет эту корутину. finally
        завершает и присоединяет процесс; CancelledError не подавляется.
        """
        receiver, sender = self._context.Pipe(duplex=False)
        process = self._context.Process(
            target=self._process_target,
            args=(sender, submission, analyzer_id, context, options),
        )
        started = False
        try:
            process.start()
            started = True
            self._processes.add(process)
            sender.close()
            while True:
                if receiver.poll():
                    try:
                        kind, value = receiver.recv()
                    except EOFError as error:
                        raise RuntimeError("Процесс завершился без результата") from error
                    if kind == "started":
                        self._on_started(value)
                    elif kind == "result":
                        return value
                    else:
                        self._raise_process_error(value)
                elif not process.is_alive():
                    raise RuntimeError(f"Процесс завершился без результата: exitcode={process.exitcode}")
                await asyncio.sleep(0.01)
        finally:
            # Процесс не должен пережить отменённое или завершённое задание.
            if started:
                if process.is_alive():
                    process.terminate()
                process.join(timeout=2)
                if process.is_alive():
                    process.kill()
                    process.join()
                self._processes.discard(process)
            receiver.close()
            sender.close()
            process.close()
