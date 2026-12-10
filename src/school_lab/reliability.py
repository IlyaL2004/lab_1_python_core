"""Ограниченные повторы анализа и восстановление по сохранённому журналу."""

import asyncio
import math
import random
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from hashlib import sha256
from time import perf_counter
from uuid import uuid4

from .errors import AnalysisFailure
from .job_executor import JobExecutor
from .job_models import JobError, JobOptions
from .reliability_adapter import ReliableProcessAdapter, classify_failure
from .reports import validate_report


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    """Вход: предел попыток и задержки в секундах. Выход: неизменяемая retry-политика."""

    max_attempts: int = 3
    base_delay_seconds: float = 0.05
    max_delay_seconds: float = 1.0
    jitter_seconds: float = 0.0

    def __post_init__(self) -> None:
        """Вход: поля политики. Выход: None либо ValueError до запуска работы."""
        if type(self.max_attempts) is not int or self.max_attempts < 1:
            raise ValueError("max_attempts должен быть положительным целым")
        for value in (self.base_delay_seconds, self.max_delay_seconds, self.jitter_seconds):
            try:
                finite = type(value) in (int, float) and math.isfinite(value)
            except OverflowError:
                finite = False
            if not finite or value < 0:
                raise ValueError("Задержки должны быть конечными неотрицательными числами")
        if self.base_delay_seconds > self.max_delay_seconds:
            raise ValueError("max_delay_seconds не может быть меньше base_delay_seconds")

    def to_dict(self) -> dict:
        """Вход: текущая политика. Выход: новый словарь для SQLite и конфигурации."""
        return asdict(self)

    def delay(self, attempt_no: int, random_value: float) -> float:
        """Вход: номер неудачной попытки и число [0,1]. Выход: capped backoff с jitter."""
        if type(attempt_no) is not int or attempt_no < 1:
            raise ValueError("attempt_no должен быть положительным целым")
        if not 0 <= random_value <= 1:
            raise ValueError("random_value должен находиться в [0,1]")
        delay = self.base_delay_seconds
        if delay:
            for _ in range(attempt_no - 1):
                delay = min(self.max_delay_seconds, delay * 2)
                if delay == self.max_delay_seconds:
                    break
        return min(self.max_delay_seconds, delay + self.jitter_seconds * random_value)


class ReliableExecutor(JobExecutor):
    """Исполнитель ЛР3 с SQLite-журналом отдельных execution attempts.

    Вход: ReliableRepository, адаптер, retry-политика, seed и лимиты.
    Выход: прежний async API submit/cancel/join/close и восстановление resume.
    sleep/random_factory/crash_hook подменяются в детерминированных тестах.
    """

    def __init__(self, repository, adapter=None, *, policy=RetryPolicy(), seed=42,
                 concurrency_limit=3, queue_limit=20, sleep=asyncio.sleep,
                 random_factory=random.Random, crash_hook=None) -> None:
        """Вход: настройки исполнения. Выход: None; работники ещё не запущены."""
        if not isinstance(policy, RetryPolicy) or type(seed) is not int:
            raise ValueError("Требуются RetryPolicy и целочисленный seed")
        super().__init__(repository, adapter if adapter is not None else ReliableProcessAdapter(),
                         concurrency_limit=concurrency_limit, queue_limit=queue_limit)
        self.policy = policy
        self.seed = seed
        self.sleep = sleep
        self.random_factory = random_factory
        self.crash_hook = crash_hook
        self._crash_error = None

    async def submit(self, submission_id, analyzer_id, context, idempotency_key,
                     options=JobOptions(), *, correlation_id=None):
        """Вход: прежний запрос и необязательная correlation_id. Выход: новый либо прежний job."""
        if not self._workers or self._closing:
            raise JobError("executor_closed", "Исполнитель не запущен или закрывается")
        previous = self.repository.get_job_by_key(idempotency_key)
        if previous is None and self.pending_count >= self.queue_limit:
            raise JobError("queue_full", "Очередь заполнена")
        policy = {**self.policy.to_dict(), "seed": self.seed}
        job, created = self.repository.create_reliable_job(
            submission_id, analyzer_id, context, idempotency_key, options,
            policy, correlation_id or str(uuid4()),
        )
        if created:
            self._enqueue(job.job_id)
        return job

    def _enqueue(self, job_id: str) -> None:
        """Вход: ID при свободном месте. Выход: None; job передан работникам ЛР3."""
        self._pending.append(job_id)
        self._idle.clear()
        self._ready.set()

    async def resume(self) -> list:
        """Вход: нет; прежний владелец остановлен. Выход: история reliable jobs после постановки.

        Сохранённый успех подтверждается без анализа. Ожидающие задания подаются
        порциями не больше queue_limit; сохранённый бюджет попыток не сбрасывается.
        """
        if not self._workers or self._closing:
            raise JobError("executor_closed", "Исполнитель не запущен")
        if self.active_count or self.pending_count:
            raise JobError("executor_busy", "Восстановление требует свободного исполнителя")
        self.repository.recover_unfinished()
        jobs = self.repository.list_reliable_jobs()
        for job in jobs:
            if job.status == "pending":
                if self.pending_count >= self.queue_limit:
                    await self.join()
                self._enqueue(job.job_id)
        return jobs

    async def join(self) -> None:
        """Вход: нет. Выход: None после очереди либо явная ошибка/тестовый crash."""
        await self._idle.wait()
        if self._crash_error is not None:
            raise self._crash_error
        await super().join()

    async def close(self) -> None:
        """Вход: нет. Выход: None после очистки; текст ошибки хранилища не раскрывается."""
        try:
            await super().close()
        except Exception:
            raise JobError("persistence_error", "Не удалось сохранить состояние при остановке") from None

    def _version(self, job) -> str:
        """Вход: job. Выход: версия, полученная от адаптера, либо явное unknown."""
        getter = getattr(self.adapter, "version_for", None)
        return getter(job.submission_id, job.analyzer_id) if getter else "unknown"

    def _delay(self, policy, seed, job, attempt_no) -> float:
        """Вход: политика и идентификаторы. Выход: jitter, независимый от порядка работников."""
        value = f"{seed}:{job.idempotency_key}:{attempt_no}".encode("utf-8")
        generator = self.random_factory(int.from_bytes(sha256(value).digest(), "big"))
        return policy.delay(attempt_no, generator.random())

    def _crash(self, point: str, job_id: str) -> None:
        """Вход: before_save/after_save и ID. Выход: вызов явно переданного тестового hook."""
        if self.crash_hook is not None:
            try:
                self.crash_hook(point, job_id)
            except BaseException as error:
                self._crash_error = error
                raise

    async def _execute(self, job_id: str) -> None:
        """Вход: ID. Выход: результат с конечным бюджетом; отмена пробрасывается."""
        attempt = None
        started = perf_counter()
        try:
            job = self.repository.start(job_id)
            stored = self.repository.get_policy(job_id)["policy"].copy()
            seed = stored.pop("seed", self.seed)
            policy = RetryPolicy(**stored)
            submission = self.repository.get_submission(job.submission_id)
            while True:
                attempts = self.repository.list_attempts(job_id)
                last = attempts[-1] if attempts else None
                if last and last["status"] == "failed" and last["error_code"] not in {"timeout", "dependency_unavailable"}:
                    self.repository.finish(job_id, "failed", last["error_code"], "Постоянная ошибка предыдущей попытки")
                    return
                if len(attempts) >= policy.max_attempts:
                    self.repository.finish(job_id, "failed", "retry_exhausted", "Исчерпан предел попыток")
                    return
                if last:
                    if last["status"] == "interrupted" and not last["next_attempt_at"]:
                        last = self.repository.schedule_retry(
                            job_id, last["attempt_no"], self._delay(policy, seed, job, last["attempt_no"]),
                        )
                    if last["next_attempt_at"]:
                        remaining = (datetime.fromisoformat(last["next_attempt_at"]) - datetime.now(timezone.utc)).total_seconds()
                        if remaining > 0:
                            await self.sleep(remaining)
                attempt = self.repository.begin_attempt(job_id, self._version(job))
                started = perf_counter()
                try:
                    report = await asyncio.wait_for(
                        self.adapter.run(submission, job.analyzer_id, job.context, job.options),
                        timeout=job.options.timeout_seconds,
                    )
                    validate_report(report, submission, job.context)
                    if report.analyzer_id != job.analyzer_id:
                        raise AnalysisFailure("Отчёт относится к другому анализатору")
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    failure = classify_failure(error)
                    retry = failure.transient and attempt["attempt_no"] < policy.max_attempts
                    delay = self._delay(policy, seed, job, attempt["attempt_no"]) if retry else 0.0
                    self.repository.finish_attempt(
                        job_id, attempt["attempt_no"], "failed", failure.code,
                        (perf_counter() - started) * 1000, retry_delay_seconds=delay,
                        analyzer_version=getattr(error, "analyzer_version", self._version(job)),
                    )
                    attempt = None
                    if retry:
                        continue
                    self.repository.finish(job_id, "failed", failure.code, failure.message)
                    return
                self.repository.set_attempt_version(job_id, attempt["attempt_no"], report.analyzer_version)
                self._crash("before_save", job_id)
                self.repository.save_result(job_id, attempt["attempt_no"], report, (perf_counter() - started) * 1000)
                attempt = None
                self._crash("after_save", job_id)
                self.repository.acknowledge(job_id)
                return
        except asyncio.CancelledError:
            if attempt is not None:
                self.repository.finish_attempt(job_id, attempt["attempt_no"], "cancelled", "cancelled",
                                               (perf_counter() - started) * 1000,
                                               analyzer_version=self._version(job))
            self.repository.finish(job_id, "cancelled", "cancelled", "Выполнение отменено")
            raise
        except Exception:
            if self._crash_error is not None:
                raise
            raise JobError("persistence_error", "Не удалось сохранить состояние выполнения") from None
