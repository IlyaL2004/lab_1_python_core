"""SQLite-журнал исполнений, канонический результат и отдельные ручные решения."""

import json
import math
import re
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .errors import AnalysisFailure
from .job_models import AnalysisJob, JobError, JobOptions, TERMINAL_STATUSES
from .job_repository import InMemoryJobRepository, SQLiteJobRepository, _now, _report_from_json
from .models import AnalysisReport
from .reports import AnalysisContext, validate_report
from .review import ReviewService, TeacherDecision

ERROR_CODES = frozenset({
    "dependency_unavailable", "timeout", "invalid_source", "invalid_submission",
    "invalid_report", "configuration_error", "adapter_error", "cancelled",
    "interrupted", "retry_exhausted", "persistence_error",
})
EVENT_FIELDS = ("correlation_id", "job_id", "attempt_no", "status", "duration_ms",
                "error_code", "analyzer_version")


def _safe_version(value: str) -> str:
    """Вход: версия анализатора; выход: короткая версия либо безопасное unknown."""
    return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.+-]{1,64}", value) else "unknown"


def _number(value: float, name: str) -> float:
    """Вход: число и имя; выход: конечное неотрицательное float либо JobError."""
    try:
        valid = type(value) in (int, float) and math.isfinite(value) and value >= 0
    except OverflowError:
        valid = False
    if not valid:
        raise JobError("configuration_error", f"Некорректный параметр {name}")
    return float(value)


def _semantic_report(report: AnalysisReport) -> dict:
    """Вход: отчёт; выход: содержательные поля без случайного ID и времени."""
    value = asdict(report)
    value.pop("report_id")
    value.pop("created_at")
    return value


def _deadline(delay_seconds: float) -> str:
    """Вход: конечная задержка; выход: UTC-срок либо ошибка диапазона даты."""
    try:
        return (datetime.now(timezone.utc) + timedelta(seconds=delay_seconds)).isoformat()
    except OverflowError as exc:
        raise JobError("configuration_error", "Задержка выходит за диапазон даты") from exc


class ReliableRepository(SQLiteJobRepository):
    """Вход: путь SQLite; выход: прежний репозиторий с добавочными таблицами ЛР4.

    Допускается один владелец обработки. Прежние методы и данные ЛР3 сохраняются;
    восстановление касается только job, зарегистрированных для надёжного режима.
    """

    def __init__(self, path: Path) -> None:
        """Вход: файл БД; выход: открытый ресурс с журналом, ACK и ручными решениями."""
        super().__init__(path)
        self.connection.executescript("""
            CREATE TABLE IF NOT EXISTS reliable_jobs (
                job_id TEXT PRIMARY KEY REFERENCES jobs(job_id),
                policy TEXT NOT NULL, correlation_id TEXT NOT NULL,
                acknowledged INTEGER NOT NULL DEFAULT 0 CHECK (acknowledged IN (0, 1))
            );
            CREATE TABLE IF NOT EXISTS execution_attempts (
                job_id TEXT NOT NULL REFERENCES reliable_jobs(job_id),
                attempt_no INTEGER NOT NULL, analyzer_version TEXT NOT NULL,
                status TEXT NOT NULL CHECK (status IN
                    ('running', 'succeeded', 'failed', 'cancelled', 'interrupted')),
                error_code TEXT, duration_ms REAL NOT NULL,
                retry_delay_seconds REAL NOT NULL DEFAULT 0, next_attempt_at TEXT,
                PRIMARY KEY (job_id, attempt_no)
            );
            CREATE TABLE IF NOT EXISTS execution_events (
                sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                correlation_id TEXT NOT NULL, job_id TEXT NOT NULL,
                attempt_no INTEGER NOT NULL, status TEXT NOT NULL,
                duration_ms REAL NOT NULL, error_code TEXT, analyzer_version TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS teacher_decisions (
                decision_id TEXT PRIMARY KEY, report_id TEXT NOT NULL REFERENCES reports(report_id),
                teacher_id TEXT NOT NULL, outcome TEXT NOT NULL CHECK
                    (outcome IN ('no_issue', 'needs_clarification', 'policy_violation')),
                rationale TEXT NOT NULL, created_at TEXT NOT NULL,
                CHECK (outcome != 'policy_violation' OR length(trim(rationale)) > 0)
            );
        """)

    def _register(self, job_id: str, policy: dict, correlation_id: str) -> None:
        """Вход: существующий job, политика и ID; выход: запись внутри транзакции."""
        if not isinstance(policy, dict) or not isinstance(correlation_id, str) or not re.fullmatch(
            r"[A-Za-z0-9_.:-]{1,128}", correlation_id,
        ):
            raise JobError("configuration_error", "Некорректная политика или correlation_id")
        try:
            payload = json.dumps(policy, sort_keys=True, allow_nan=False, ensure_ascii=True)
        except (TypeError, ValueError) as exc:
            raise JobError("configuration_error", "Политика должна быть JSON-объектом") from exc
        job = self._require_job(job_id)
        previous = self.get_policy(job_id)
        if previous is not None:
            if previous != {"policy": json.loads(payload), "correlation_id": correlation_id}:
                raise JobError("conflict", "У задания уже другие настройки повторов")
            return
        self.connection.execute("INSERT INTO reliable_jobs(job_id, policy, correlation_id) VALUES (?, ?, ?)",
                                (job_id, payload, correlation_id))
        self._event(job_id, 0, job.status, 0.0, None, "unknown")

    def register_job(self, job_id: str, policy: dict, correlation_id: str) -> None:
        """Вход: job, политика и correlation_id; выход: None, настройки сохранены."""
        with self._transaction():
            self._register(job_id, policy, correlation_id)

    def create_reliable_job(
        self, submission_id: str, analyzer_id: str, context: AnalysisContext,
        key: str, options: JobOptions, policy: dict, correlation_id: str,
    ) -> tuple[AnalysisJob, bool]:
        """Вход: запрос анализа и повторов; выход: (job, created), обе записи атомарны.

        Прежняя проверка запроса используется через временный репозиторий с одной
        сдачей. Существующий ключ возвращает исходные настройки без нового запуска.
        """
        with self._transaction():
            submission = self.get_submission(submission_id)
            if submission is None:
                raise JobError("not_found", "Сдача не найдена")
            with InMemoryJobRepository() as validation:
                validation.add_submission(submission)
                draft, _ = validation.create_job(submission_id, analyzer_id, context, key, options)
            identity = (draft.submission_hash, draft.analyzer_id, draft.config_hash)
            previous = self.get_job_by_key(key)
            if previous is not None:
                if (previous.submission_hash, previous.analyzer_id, previous.config_hash) != identity:
                    raise JobError("conflict", "Ключ запуска уже связан с другим запросом")
                if self.get_policy(previous.job_id) is None:
                    self._register(previous.job_id, policy, correlation_id)
                return previous, False
            attempts = [item.attempt_no for item in self.list_jobs()
                        if (item.submission_hash, item.analyzer_id, item.config_hash) == identity]
            job = replace(draft, attempt_no=max(attempts, default=0) + 1)
            self._put_job(job)
            self._register(job.job_id, policy, correlation_id)
            return job, True

    def get_policy(self, job_id: str) -> dict | None:
        """Вход: ID; выход: отдельный словарь policy/correlation_id либо None."""
        self._ensure_open()
        row = self.connection.execute("SELECT policy, correlation_id FROM reliable_jobs WHERE job_id=?",
                                      (job_id,)).fetchone()
        return {"policy": json.loads(row[0]), "correlation_id": row[1]} if row else None

    def list_reliable_jobs(self) -> list[AnalysisJob]:
        """Вход: нет; выход: зарегистрированные job в порядке постановки."""
        self._ensure_open()
        identifiers = self.connection.execute("SELECT job_id FROM reliable_jobs ORDER BY rowid").fetchall()
        return [self.get_job(row[0]) for row in identifiers]

    def _event(self, job_id: str, attempt_no: int, status: str, duration_ms: float,
               error_code: str | None, analyzer_version: str) -> None:
        """Вход: семь разрешённых полей; выход: append без кода и сообщений ошибок."""
        registration = self.get_policy(job_id)
        self.connection.execute("""INSERT INTO execution_events
            (correlation_id, job_id, attempt_no, status, duration_ms, error_code, analyzer_version)
            VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (registration["correlation_id"], job_id, attempt_no, status, duration_ms,
             error_code, _safe_version(analyzer_version)))

    def list_attempts(self, job_id: str) -> list[dict]:
        """Вход: job ID; выход: все исполнения и сроки повторов, по attempt_no."""
        self._ensure_open()
        cursor = self.connection.execute("SELECT * FROM execution_attempts WHERE job_id=? ORDER BY attempt_no",
                                         (job_id,))
        names = [column[0] for column in cursor.description]
        return [dict(zip(names, row)) for row in cursor]

    def _attempt(self, job_id: str, attempt_no: int) -> dict:
        """Вход: job и номер; выход: существующая попытка либо not_found."""
        if type(attempt_no) is not int or attempt_no < 1:
            raise JobError("configuration_error", "Номер исполнения должен быть положительным целым")
        for attempt in self.list_attempts(job_id):
            if attempt["attempt_no"] == attempt_no:
                return attempt
        raise JobError("not_found", "Исполнение задания не найдено")

    def begin_attempt(self, job_id: str, analyzer_version: str) -> dict:
        """Вход: running job и версия; выход: очередное исполнение со статусом running."""
        with self._transaction():
            job = self._require_job(job_id)
            if job.status != "running" or self.get_policy(job_id) is None:
                raise JobError("invalid_state", "Нужен зарегистрированный running-job")
            attempts = self.list_attempts(job_id)
            if any(item["status"] == "running" for item in attempts):
                raise JobError("invalid_state", "У job уже есть выполняющееся исполнение")
            number = len(attempts) + 1
            version = _safe_version(analyzer_version)
            self.connection.execute("""INSERT INTO execution_attempts
                (job_id, attempt_no, analyzer_version, status, duration_ms)
                VALUES (?, ?, ?, 'running', 0)""", (job_id, number, version))
            self._event(job_id, number, "running", 0.0, None, version)
            return self._attempt(job_id, number)

    def set_attempt_version(self, job_id: str, attempt_no: int, version: str) -> None:
        """Вход: выполняющаяся попытка и версия; выход: None, версия записана в журнал."""
        with self._transaction():
            attempt = self._attempt(job_id, attempt_no)
            if attempt["status"] != "running":
                raise JobError("invalid_state", "Завершённое исполнение неизменяемо")
            safe = _safe_version(version)
            self.connection.execute("UPDATE execution_attempts SET analyzer_version=? WHERE job_id=? AND attempt_no=?",
                                    (safe, job_id, attempt_no))
            self._event(job_id, attempt_no, "running", 0.0, None, safe)

    def _finish_attempt(self, job_id: str, attempt_no: int, status: str,
                        error_code: str | None, duration_ms: float,
                        retry_delay_seconds: float = 0.0, analyzer_version: str | None = None) -> None:
        """Вход: проверенные параметры завершения; выход: запись в текущей транзакции."""
        attempt = self._attempt(job_id, attempt_no)
        if attempt["status"] != "running":
            raise JobError("invalid_state", "Завершённое исполнение неизменяемо")
        version = _safe_version(analyzer_version) if analyzer_version is not None else attempt["analyzer_version"]
        deadline = _deadline(retry_delay_seconds) if retry_delay_seconds else None
        self.connection.execute("""UPDATE execution_attempts SET status=?, error_code=?, duration_ms=?,
            retry_delay_seconds=?, next_attempt_at=?, analyzer_version=? WHERE job_id=? AND attempt_no=?""",
            (status, error_code, duration_ms, retry_delay_seconds, deadline, version, job_id, attempt_no))
        self._event(job_id, attempt_no, status, duration_ms, error_code, version)

    def finish_attempt(self, job_id: str, attempt_no: int, status: str,
                       error_code: str, duration_ms: float, *, retry_delay_seconds: float = 0.0,
                       analyzer_version: str | None = None) -> None:
        """Вход: исполнение, failed/cancelled/interrupted, код, длительность и backoff.

        Выход: None; терминальная запись сохраняется вместе с безопасным событием.
        Срок следующей попытки переживает перезапуск. Внешний job меняет исполнитель.
        """
        if status not in {"failed", "cancelled", "interrupted"}:
            raise JobError("invalid_state", "Успех сохраняется только вместе с отчётом")
        duration = _number(duration_ms, "duration_ms")
        delay = _number(retry_delay_seconds, "retry_delay_seconds")
        code = error_code if isinstance(error_code, str) and error_code in ERROR_CODES else "adapter_error"
        with self._transaction():
            self._finish_attempt(job_id, attempt_no, status, code, duration, delay, analyzer_version)

    def save_result(self, job_id: str, attempt_no: int, report: AnalysisReport,
                    duration_ms: float) -> AnalysisReport:
        """Вход: job, исполнение и отчёт; выход: единственный канонический отчёт.

        Job, отчёт и исполнение фиксируются вместе. Повтор с теми же содержательными
        полями возвращает прежний отчёт; другие поля, кроме report_id/time, — conflict.
        """
        duration = _number(duration_ms, "duration_ms")
        with self._transaction():
            job = self._require_job(job_id)
            self._attempt(job_id, attempt_no)
            submission = self.get_submission(job.submission_id)
            try:
                validate_report(report, submission, job.context)
                if (report.submission_hash != job.submission_hash or report.config_hash != job.config_hash
                        or report.analyzer_id != job.analyzer_id):
                    raise AnalysisFailure("Отчёт относится к другому заданию")
            except AnalysisFailure as exc:
                raise JobError("invalid_report", "Отчёт не прошёл проверку") from exc
            previous = self.get_report(job_id)
            if previous is not None:
                if _semantic_report(previous) != _semantic_report(report):
                    raise JobError("conflict", "Для job уже сохранён другой результат")
                return previous
            if job.status != "running":
                raise JobError("invalid_state", "Результат ожидается только у running-job")
            self._finish_attempt(job_id, attempt_no, "succeeded", None, duration,
                                 analyzer_version=report.analyzer_version)
            self._put_report(job_id, report)
            now = _now()
            self._put_job(replace(job, status="succeeded", updated_at=now, finished_at=now))
            return report

    def schedule_retry(self, job_id: str, attempt_no: int, delay_seconds: float) -> dict:
        """Вход: failed/interrupted исполнение и задержка; выход: запись со сроком.

        Повтор сохраняет первый deadline. Исходный статус, код ошибки и длительность
        не заменяются; назначение срока добавляет отдельное событие журнала.
        """
        delay = _number(delay_seconds, "delay_seconds")
        with self._transaction():
            job = self._require_job(job_id)
            attempt = self._attempt(job_id, attempt_no)
            if job.status not in {"pending", "running"} or attempt["status"] not in {"failed", "interrupted"}:
                raise JobError("invalid_state", "Эта попытка не допускает назначения повтора")
            if attempt["next_attempt_at"] is None:
                deadline = _deadline(delay)
                self.connection.execute("""UPDATE execution_attempts SET retry_delay_seconds=?,
                    next_attempt_at=? WHERE job_id=? AND attempt_no=?""", (delay, deadline, job_id, attempt_no))
                self._event(job_id, attempt_no, "retry_scheduled", 0.0, None, attempt["analyzer_version"])
            return self._attempt(job_id, attempt_no)

    def _acknowledge(self, job_id: str) -> None:
        """Вход: успешный job; выход: ACK и событие внутри текущей транзакции."""
        job = self._require_job(job_id)
        if self.get_policy(job_id) is None or job.status != "succeeded" or self.get_report(job_id) is None:
            raise JobError("invalid_state", "Подтверждается только сохранённый результат")
        if self.is_acknowledged(job_id):
            return
        self.connection.execute("UPDATE reliable_jobs SET acknowledged=1 WHERE job_id=?", (job_id,))
        attempts = self.list_attempts(job_id)
        final = attempts[-1] if attempts else {"attempt_no": 0, "analyzer_version": "unknown"}
        self._event(job_id, final["attempt_no"], "acknowledged", 0.0, None, final["analyzer_version"])

    def acknowledge(self, job_id: str) -> None:
        """Вход: job; выход: None, идемпотентное подтверждение уже сохранённого отчёта."""
        with self._transaction():
            self._acknowledge(job_id)

    def is_acknowledged(self, job_id: str) -> bool:
        """Вход: job; выход: bool, был ли результат подтверждён."""
        self._ensure_open()
        row = self.connection.execute("SELECT acknowledged FROM reliable_jobs WHERE job_id=?", (job_id,)).fetchone()
        return bool(row and row[0])

    def finish(self, job_id: str, status: str, error_code: str, error_message: str) -> AnalysisJob:
        """Вход: failed/cancelled и причина; выход: terminal-job вместе с событием.

        Для обычного job действует прежний контракт. В журнал надёжного режима
        попадает только разрешённый код; исходное сообщение исключения не пишется.
        """
        if self.get_policy(job_id) is None:
            return super().finish(job_id, status, error_code, error_message)
        if status not in {"failed", "cancelled"}:
            raise JobError("invalid_state", "Успех сохраняется только вместе с отчётом")
        if not isinstance(error_code, str) or not error_code.strip():
            raise JobError("configuration_error", "Код причины обязателен")
        if not isinstance(error_message, str) or not error_message.strip():
            raise JobError("configuration_error", "Описание причины обязательно")
        code = error_code if error_code in ERROR_CODES else "adapter_error"
        with self._transaction():
            job = self._require_job(job_id)
            if job.status in TERMINAL_STATUSES:
                raise JobError("invalid_state", "Терминальная попытка неизменяема")
            now = _now()
            updated = replace(job, status=status, updated_at=now, finished_at=now,
                              error_code=code, error_message=error_message)
            self._put_job(updated)
            attempts = self.list_attempts(job_id)
            last = attempts[-1] if attempts else {"attempt_no": 0, "analyzer_version": "unknown"}
            self._event(job_id, last["attempt_no"], status, 0.0, code, last["analyzer_version"])
            return updated

    def recover_unfinished(self) -> dict:
        """Вход: нет, прежний владелец остановлен; выход: ID для продолжения/ACK.

        Running-исполнение становится interrupted, outer job — pending. История
        законченных исполнений и backoff сохраняется. Сохранённый успех лишь ACK.
        """
        resumed, acknowledged = [], []
        with self._transaction():
            for job in self.list_reliable_jobs():
                if job.status == "succeeded":
                    if not self.is_acknowledged(job.job_id):
                        self._acknowledge(job.job_id)
                        acknowledged.append(job.job_id)
                elif job.status in {"pending", "running"}:
                    attempts = self.list_attempts(job.job_id)
                    if attempts and attempts[-1]["status"] == "cancelled":
                        now = _now()
                        self._put_job(replace(job, status="cancelled", updated_at=now, finished_at=now,
                                              error_code="cancelled", error_message="Отмена сохранена до остановки"))
                        self._event(job.job_id, attempts[-1]["attempt_no"], "cancelled", 0.0,
                                    "cancelled", attempts[-1]["analyzer_version"])
                        continue
                    for attempt in attempts:
                        if attempt["status"] == "running":
                            self._finish_attempt(job.job_id, attempt["attempt_no"], "interrupted",
                                                 "interrupted", attempt["duration_ms"])
                    if job.status == "running":
                        now = _now()
                        self._put_job(replace(job, status="pending", updated_at=now, started_at=None,
                                              finished_at=None, error_code=None, error_message=None))
                        attempts = self.list_attempts(job.job_id)
                        last = attempts[-1] if attempts else {"attempt_no": 0, "analyzer_version": "unknown"}
                        self._event(job.job_id, last["attempt_no"], "recovered", 0.0, None,
                                    last["analyzer_version"])
                    resumed.append(job.job_id)
        return {"resumed_job_ids": resumed, "acknowledged_job_ids": acknowledged}

    def list_events(self) -> list[dict]:
        """Вход: нет; выход: события только с семью разрешёнными полями."""
        self._ensure_open()
        rows = self.connection.execute("SELECT " + ", ".join(EVENT_FIELDS) + " FROM execution_events ORDER BY sequence")
        return [dict(zip(EVENT_FIELDS, row)) for row in rows]

    def diagnostics(self) -> dict:
        """Вход: нет; выход: статусы, длительности, повторы, завершённые ID и проблемы."""
        jobs = self.list_reliable_jobs()
        counts = {status: sum(job.status == status for job in jobs)
                  for status in ("pending", "running", "succeeded", "failed", "cancelled")}
        attempts = [attempt for job in jobs for attempt in self.list_attempts(job.job_id)]
        durations = [item["duration_ms"] for item in attempts if item["status"] != "running"]
        return {"status_counts": counts, "attempts": len(attempts),
                "retries": sum(max(0, len(self.list_attempts(job.job_id)) - 1) for job in jobs),
                "duration_ms": {"total": sum(durations), "mean": sum(durations) / len(durations) if durations else 0.0},
                "completed_job_ids": [job.job_id for job in jobs if job.status in TERMINAL_STATUSES],
                "acknowledged_job_ids": [job.job_id for job in jobs if self.is_acknowledged(job.job_id)],
                "problems": [event for event in self.list_events() if event["error_code"] is not None]}

    def get_report_by_id(self, report_id: str) -> AnalysisReport | None:
        """Вход: ID отчёта; выход: прежний AnalysisReport либо None."""
        self._ensure_open()
        row = self.connection.execute("SELECT payload FROM reports WHERE report_id=?", (report_id,)).fetchone()
        return _report_from_json(row[0]) if row else None

    def _insert_decision(self, decision: TeacherDecision) -> None:
        """Вход: проверенное ручное решение; выход: append, прежние решения не меняются."""
        with self._transaction():
            if self.get_report_by_id(decision.report_id) is None:
                raise JobError("not_found", "Отчёт не найден")
            self.connection.execute("INSERT INTO teacher_decisions VALUES (?, ?, ?, ?, ?, ?)",
                                    tuple(asdict(decision).values()))

    def add_decision(self, report_id: str, teacher_id: str, outcome: str, rationale: str) -> TeacherDecision:
        """Вход: поля ручного решения; выход: отдельный TeacherDecision."""
        return ReviewService(self).add_decision(report_id, teacher_id, outcome, rationale)

    def list_decisions(self, report_id: str) -> list[TeacherDecision]:
        """Вход: ID отчёта; выход: все решения без перезаписи истории."""
        if self.get_report_by_id(report_id) is None:
            raise JobError("not_found", "Отчёт не найден")
        rows = self.connection.execute("SELECT * FROM teacher_decisions WHERE report_id=? ORDER BY rowid", (report_id,))
        return [TeacherDecision(*row) for row in rows]

    def student_view(self, report_id: str, student_id: str) -> dict:
        """Вход: отчёт и ID студента; выход: свой отчёт и публичная обратная связь."""
        return ReviewService(self).student_view(report_id, student_id)
