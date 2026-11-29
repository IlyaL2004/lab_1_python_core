"""Ограниченная очередь заданий с отменой, тайм-аутами и сохранением статусов."""

import asyncio
from collections import deque

from .errors import AnalysisFailure
from .job_adapters import JobAdapter, ProcessAnalyzerAdapter
from .job_models import AnalysisJob, JobError, JobOptions, TERMINAL_STATUSES
from .job_repository import JobRepository
from .reports import AnalysisContext, validate_report


def _error_message(error: BaseException) -> str:
    """Вход: исключение. Выход: непустое описание для сохранённого статуса."""
    return str(error).strip() or type(error).__name__


class JobExecutor:
    """Управляет очередью и фиксированным числом асинхронных работников.

    Вход: repository, adapter; положительные concurrency_limit и queue_limit.
    Выход: async context manager с submit, cancel, join и close.
    Очередь ограничивает ожидающие задания, выполняющиеся считаются отдельно.
    Политика collect-errors: ошибка одного анализа не отменяет остальные.
    """

    def __init__(
        self, repository: JobRepository, adapter: JobAdapter | None = None,
        *, concurrency_limit: int = 3, queue_limit: int = 20,
    ) -> None:
        """Вход: хранилище, адаптер, лимиты. Выход: None; ресурсы ещё не запущены."""
        for name, value in (("concurrency_limit", concurrency_limit), ("queue_limit", queue_limit)):
            if type(value) is not int or value < 1:
                raise ValueError(f"{name} должен быть положительным целым")
        self.repository = repository
        self.adapter = adapter if adapter is not None else ProcessAnalyzerAdapter()
        self.concurrency_limit = concurrency_limit
        self.queue_limit = queue_limit
        self.peak_running = 0
        self._pending = deque()
        self._running = {}
        self._workers = []
        self._ready = asyncio.Event()
        self._idle = asyncio.Event()
        self._idle.set()
        self._closing = False
        self._closed = False
        self._close_task = None
        self._fatal_errors = []

    @property
    def active_count(self) -> int:
        """Вход: нет. Выход: число выполняющихся управляемых заданий."""
        return len(self._running)

    @property
    def pending_count(self) -> int:
        """Вход: нет. Выход: число ожидающих заданий."""
        return len(self._pending)

    async def __aenter__(self):
        """Вход: нет. Выход: запущенный исполнитель."""
        await self.start()
        return self

    async def __aexit__(self, exc_type, exc_value, traceback) -> None:
        """Вход: сведения об исключении. Выход: None; вся работа остановлена."""
        await self.close()

    async def start(self) -> None:
        """Вход: нет. Выход: None; созданы работники, прежние job не возобновляются."""
        if self._closing or self._closed:
            raise JobError("executor_closed", "Исполнитель уже остановлен")
        if not self._workers:
            self._workers = [
                asyncio.create_task(self._worker(), name=f"analysis-worker-{number}")
                for number in range(self.concurrency_limit)
            ]

    async def submit(
        self, submission_id: str, analyzer_id: str, context: AnalysisContext,
        idempotency_key: str, options: JobOptions = JobOptions(),
    ) -> AnalysisJob:
        """Поставить запрос в очередь отдельно от его выполнения.

        Вход: ID принятой сдачи, анализатор, контекст, ключ и настройки запуска.
        Выход: новый pending-job либо прежний job одинакового ключа/содержимого.
        Переполнение вызывает queue_full до создания job; сдача сохраняется.
        """
        if not self._workers or self._closing:
            raise JobError("executor_closed", "Исполнитель не запущен или закрывается")
        existing = self.repository.get_job_by_key(idempotency_key)
        if existing is None and len(self._pending) >= self.queue_limit:
            raise JobError("queue_full", "Очередь заполнена")
        job, created = self.repository.create_job(
            submission_id, analyzer_id, context, idempotency_key, options,
        )
        if created:
            self._pending.append(job.job_id)
            self._idle.clear()
            self._ready.set()
        return job

    async def cancel(self, job_id: str) -> AnalysisJob:
        """Отменить ожидающее или выполняющееся задание и дождаться очистки.

        Вход: job_id. Выход: сохранённый terminal-job; завершённый не меняется.
        Отмена running-job передаётся адаптеру через Task.cancel().
        """
        job = self.repository.get_job(job_id)
        if job is None:
            raise JobError("not_found", "Задание не найдено")
        if job.status in TERMINAL_STATUSES:
            return job
        if job_id in self._pending:
            job = self.repository.finish(job_id, "cancelled", "cancelled", "Отменено до запуска")
            self._pending.remove(job_id)
            if not self._pending and not self._running:
                self._idle.set()
            return job
        task = self._running.get(job_id)
        if task is None:
            raise JobError("not_owned", "Задание не выполняется этим исполнителем")
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        job = self.repository.get_job(job_id)
        if job.status not in TERMINAL_STATUSES:
            # Task.cancel может сработать до первой инструкции _execute.
            job = self.repository.finish(job_id, "cancelled", "cancelled", "Отменено до запуска")
        return job

    async def join(self) -> None:
        """Вход: нет. Выход: None после всех job; ошибка хранилища не скрывается."""
        await self._idle.wait()
        if self._fatal_errors:
            raise JobError("executor_error", _error_message(self._fatal_errors[0])) from self._fatal_errors[0]

    async def close(self) -> None:
        """Вход: нет. Выход: None после отмены очереди и освобождения всех ресурсов."""
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._shutdown())
        try:
            await asyncio.shield(self._close_task)
        except asyncio.CancelledError:
            await self._close_task
            raise

    async def _shutdown(self) -> None:
        """Вход: нет. Выход: None; окончательная остановка без фоновых job."""
        self._closing = True
        pending = list(self._pending)
        self._pending.clear()
        running = dict(self._running)
        # Остановка работы не зависит от доступности хранилища статусов.
        for task in running.values():
            task.cancel()
        errors = []
        for job_id in pending:
            try:
                self.repository.finish(job_id, "cancelled", "cancelled", "Отменено до запуска")
            except Exception as error:
                errors.append(error)
        outcomes = await asyncio.gather(*running.values(), return_exceptions=True)
        for job_id, outcome in zip(running, outcomes):
            if isinstance(outcome, Exception):
                errors.append(outcome)
            elif isinstance(outcome, asyncio.CancelledError):
                try:
                    job = self.repository.get_job(job_id)
                    if job.status not in TERMINAL_STATUSES:
                        # Задача могла быть отменена до начала _execute.
                        self.repository.finish(job_id, "cancelled", "cancelled", "Отменено до запуска")
                except Exception as error:
                    errors.append(error)
        self._ready.set()
        worker_outcomes = await asyncio.gather(*self._workers, return_exceptions=True)
        errors.extend(value for value in worker_outcomes if isinstance(value, Exception))
        self._workers.clear()
        self._closed = True
        self._idle.set()
        if errors:
            raise JobError("executor_error", _error_message(errors[0])) from errors[0]

    async def _worker(self) -> None:
        """Вход: нет. Выход: None после остановки; каждый раз выполняется один job."""
        while True:
            await self._ready.wait()
            if self._closing and not self._pending:
                return
            if not self._pending:
                self._ready.clear()
                continue
            job_id = self._pending.popleft()
            if not self._pending:
                self._ready.clear()
            task = asyncio.create_task(self._execute(job_id), name=f"analysis-job-{job_id}")
            self._running[job_id] = task
            self.peak_running = max(self.peak_running, len(self._running))
            result = (await asyncio.gather(task, return_exceptions=True))[0]
            if isinstance(result, Exception):
                self._fatal_errors.append(result)
            self._running.pop(job_id)
            if not self._pending and not self._running:
                self._idle.set()

    async def _execute(self, job_id: str) -> None:
        """Вход: job_id. Выход: None; terminal-статус сохранён, отмена проброшена."""
        job = self.repository.start(job_id)
        submission = self.repository.get_submission(job.submission_id)
        try:
            report = await asyncio.wait_for(
                self.adapter.run(submission, job.analyzer_id, job.context, job.options),
                timeout=job.options.timeout_seconds,
            )
            validate_report(report, submission, job.context)
            if report.analyzer_id != job.analyzer_id:
                raise AnalysisFailure("Отчёт относится к другому анализатору")
        except asyncio.CancelledError:
            self.repository.finish(job_id, "cancelled", "cancelled", "Отменено во время выполнения")
            raise
        except TimeoutError:
            self.repository.finish(job_id, "failed", "timeout", "Превышен тайм-аут задания")
        except AnalysisFailure as error:
            self.repository.finish(job_id, "failed", "invalid_report", _error_message(error))
        except Exception as error:
            self.repository.finish(job_id, "failed", "adapter_error", _error_message(error))
        else:
            try:
                self.repository.complete_success(job_id, report)
            except Exception as error:
                self.repository.finish(job_id, "failed", "persistence_error", _error_message(error))
