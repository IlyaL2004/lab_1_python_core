"""Общий контракт истории заданий и реализации в памяти и SQLite."""

import json
import sqlite3
from contextlib import contextmanager
from dataclasses import asdict, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol
from uuid import uuid4

from .errors import AnalysisFailure, SubmissionError
from .hashing import stable_hash, submission_hash
from .job_models import AnalysisJob, JobError, JobOptions, TERMINAL_STATUSES
from .models import AnalysisReport, Assignment, Evidence, Finding, Submission
from .parsing import parse_submission, require_string
from .reports import AnalysisContext, validate_report


def _now() -> str:
    """Вход: нет; выход: текущее UTC-время в ISO-формате с часовым поясом."""
    return datetime.now(timezone.utc).isoformat()


def _json(value: object) -> str:
    """Вход: значение для JSON; выход: строка UTF-8 без NaN/Infinity."""
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _job_from_json(text: str) -> AnalysisJob:
    """Вход: сохранённый JSON; выход: задание с восстановленными моделями."""
    raw = json.loads(text)
    context = raw["context"]
    assignment = context["assignment"]
    assignment["requirements"] = tuple(assignment["requirements"])
    raw["context"] = AnalysisContext(
        Assignment(**assignment), context["mode"], context["config_version"],
    )
    raw["options"] = JobOptions(**raw["options"])
    return AnalysisJob(**raw)


def _report_from_json(text: str) -> AnalysisReport:
    """Вход: сохранённый JSON; выход: отчёт с кортежами Finding/Evidence."""
    raw = json.loads(text)
    raw["findings"] = tuple(
        Finding(
            kind=item["kind"], score=item["score"],
            evidence=tuple(Evidence(**reference) for reference in item["evidence"]),
            explanation=item["explanation"],
        )
        for item in raw["findings"]
    )
    return AnalysisReport(**raw)


class JobRepository(Protocol):
    """Хранилище версий сдач, попыток и отчётов; записи успеха атомарны."""

    def add_submission(self, value: Submission) -> str:
        """Вход: сдача; выход: accepted/duplicate либо ошибка конфликта ID."""
        ...

    def get_submission(self, submission_id: str) -> Submission | None:
        """Вход: ID сдачи; выход: исходная версия либо None."""
        ...

    def create_job(self, submission_id: str, analyzer_id: str, context: AnalysisContext,
                   idempotency_key: str, options: JobOptions) -> tuple[AnalysisJob, bool]:
        """Вход: запрос; выход: (попытка, создана ли новая запись)."""
        ...

    def get_job(self, job_id: str) -> AnalysisJob | None:
        """Вход: ID попытки; выход: сохранённое состояние либо None."""
        ...

    def get_job_by_key(self, idempotency_key: str) -> AnalysisJob | None:
        """Вход: ключ запуска; выход: его попытка либо None."""
        ...

    def list_jobs(self) -> list[AnalysisJob]:
        """Вход: нет; выход: попытки в порядке их постановки."""
        ...

    def start(self, job_id: str) -> AnalysisJob:
        """Вход: pending ID; выход: running с временем начала."""
        ...

    def finish(self, job_id: str, status: str, error_code: str,
               error_message: str) -> AnalysisJob:
        """Вход: ID, failed/cancelled, причина; выход: терминальная попытка."""
        ...

    def complete_success(self, job_id: str, report: AnalysisReport) -> AnalysisJob:
        """Вход: running ID и отчёт; выход: succeeded, сохранённый вместе с отчётом."""
        ...

    def get_report(self, job_id: str) -> AnalysisReport | None:
        """Вход: ID попытки; выход: её сохранённый отчёт либо None."""
        ...

    def interrupt_unfinished(self) -> list[str]:
        """Вход: нет; выход: ID прежних pending/running, помеченных failed/interrupted."""
        ...

    def close(self) -> None:
        """Вход: нет; выход: None, освобождён ресурс хранилища."""
        ...


class _JobOperations:
    """Общие проверки и переходы; конкретное хранилище задаёт чтение и запись."""

    def __enter__(self):
        """Вход: нет; выход: открытый репозиторий для блока with."""
        self._ensure_open()
        return self

    def __exit__(self, *exc) -> None:
        """Вход: сведения об исключении; выход: None, ресурс закрыт."""
        self.close()

    def _ensure_open(self) -> None:
        """Вход: состояние ресурса; выход: None либо ошибка закрытого хранилища."""
        if self._closed:
            raise JobError("storage_closed", "Репозиторий закрыт")

    def _require_job(self, job_id: str) -> AnalysisJob:
        """Вход: ID; выход: существующая попытка либо not_found."""
        job = self.get_job(job_id)
        if job is None:
            raise JobError("not_found", "Задание не найдено")
        return job

    def add_submission(self, value: Submission) -> str:
        """Вход: сдача; выход: accepted/duplicate; исходная версия не заменяется."""
        if not isinstance(value, Submission):
            raise JobError("schema_error", "Ожидается Submission")
        try:
            value = parse_submission(asdict(value))
        except SubmissionError as exc:
            raise JobError(exc.code, str(exc)) from exc
        with self._transaction():
            previous = self.get_submission(value.submission_id)
            if previous is not None:
                if submission_hash(previous) != submission_hash(value):
                    raise JobError("conflict", "Для другой версии сдачи требуется новый ID")
                return "duplicate"
            self._put_submission(value)
        return "accepted"

    def create_job(self, submission_id: str, analyzer_id: str, context: AnalysisContext,
                   idempotency_key: str, options: JobOptions) -> tuple[AnalysisJob, bool]:
        """Вход: версия, анализатор, контекст, ключ и параметры; выход: (job, created).

        Повтор ключа сравнивает только submission_hash/analyzer_id/config_hash.
        Для новой попытки нужен новый ключ; параметры прежней попытки сохраняются.
        """
        try:
            for name, value in (("submission_id", submission_id), ("analyzer_id", analyzer_id),
                                ("idempotency_key", idempotency_key)):
                require_string(value, name)
            if not isinstance(context, AnalysisContext) or not isinstance(context.assignment, Assignment):
                raise JobError("configuration_error", "Требуется AnalysisContext с Assignment")
            assignment = context.assignment
            name = require_string(assignment.assignment_id, "assignment_id")
            template = require_string(assignment.allowed_template, "allowed_template", nonempty=False)
            if not isinstance(assignment.requirements, (list, tuple)):
                raise JobError("configuration_error", "requirements должен быть списком или кортежем строк")
            requirements = tuple(require_string(item, "requirements") for item in assignment.requirements)
            context = replace(context, assignment=Assignment(name, template, requirements))
            require_string(context.config_version, "config_version")
            if context.mode not in ("baseline", "stub"):
                raise JobError("configuration_error", "Неизвестный режим анализа")
            if not isinstance(options, JobOptions):
                raise JobError("configuration_error", "Требуется JobOptions")
        except SubmissionError as exc:
            raise JobError("configuration_error", str(exc)) from exc
        with self._transaction():
            submission = self.get_submission(submission_id)
            if submission is None:
                raise JobError("not_found", "Сдача не найдена")
            if submission.assignment_id != context.assignment.assignment_id:
                raise JobError("configuration_error", "Контекст относится к другому заданию")
            digest = submission_hash(submission)
            config_hash = stable_hash(context.config_payload())
            identity = (digest, analyzer_id, config_hash)
            previous = self.get_job_by_key(idempotency_key)
            if previous is not None:
                if (previous.submission_hash, previous.analyzer_id, previous.config_hash) != identity:
                    raise JobError("conflict", "Ключ запуска уже связан с другим запросом")
                return previous, False
            attempts = [job.attempt_no for job in self.list_jobs()
                        if (job.submission_hash, job.analyzer_id, job.config_hash) == identity]
            created = _now()
            job = AnalysisJob(
                job_id=str(uuid4()), submission_id=submission_id, submission_hash=digest,
                analyzer_id=analyzer_id, config_hash=config_hash, status="pending",
                attempt_no=max(attempts, default=0) + 1, idempotency_key=idempotency_key,
                created_at=created, updated_at=created, context=context, options=options,
            )
            self._put_job(job)
            return job, True

    def start(self, job_id: str) -> AnalysisJob:
        """Вход: ID pending; выход: running либо ошибка недопустимого перехода."""
        with self._transaction():
            job = self._require_job(job_id)
            if job.status != "pending":
                raise JobError("invalid_state", "Начать можно только pending-задание")
            now = _now()
            updated = replace(job, status="running", started_at=now, updated_at=now)
            self._put_job(updated)
            return updated

    def finish(self, job_id: str, status: str, error_code: str,
               error_message: str) -> AnalysisJob:
        """Вход: ID, failed/cancelled и причина; выход: терминальное состояние."""
        if status not in ("failed", "cancelled"):
            raise JobError("invalid_state", "Успех сохраняется только вместе с отчётом")
        if not isinstance(error_code, str) or not error_code.strip():
            raise JobError("configuration_error", "Код причины обязателен")
        if not isinstance(error_message, str) or not error_message.strip():
            raise JobError("configuration_error", "Описание причины обязательно")
        with self._transaction():
            job = self._require_job(job_id)
            if job.status in TERMINAL_STATUSES:
                raise JobError("invalid_state", "Терминальная попытка неизменяема")
            now = _now()
            updated = replace(job, status=status, updated_at=now, finished_at=now,
                              error_code=error_code, error_message=error_message)
            self._put_job(updated)
            return updated

    def complete_success(self, job_id: str, report: AnalysisReport) -> AnalysisJob:
        """Вход: running ID и отчёт; выход: атомарно сохранённые succeeded и отчёт.

        При ошибке проверки или записи ни статус, ни отчёт не изменяются.
        """
        with self._transaction():
            job = self._require_job(job_id)
            if job.status != "running":
                raise JobError("invalid_state", "Завершить успешно можно только running-задание")
            submission = self.get_submission(job.submission_id)
            try:
                validate_report(report, submission, job.context)
                if report.submission_hash != job.submission_hash or report.config_hash != job.config_hash:
                    raise AnalysisFailure("Хеши отчёта не соответствуют поставленному заданию")
                if report.analyzer_id != job.analyzer_id:
                    raise AnalysisFailure("Отчёт относится к другому анализатору")
            except AnalysisFailure as exc:
                raise JobError("invalid_report", str(exc)) from exc
            now = _now()
            updated = replace(job, status="succeeded", updated_at=now, finished_at=now)
            self._put_report(job_id, report)
            self._put_job(updated)
            return updated

    def interrupt_unfinished(self) -> list[str]:
        """Вход: нет; выход: ID прерванных попыток, без возобновления выполнения.

        Вызывается новым владельцем исполнителя после остановки прежнего процесса.
        Чтение status/report само по себе историю не изменяет.
        """
        with self._transaction():
            interrupted = []
            for job in self.list_jobs():
                if job.status not in TERMINAL_STATUSES:
                    now = _now()
                    self._put_job(replace(
                        job, status="failed", updated_at=now, finished_at=now,
                        error_code="interrupted", error_message="Предыдущий запуск не завершил попытку",
                    ))
                    interrupted.append(job.job_id)
            return interrupted


class InMemoryJobRepository(_JobOperations):
    """История в памяти. Вход конструктора: нет; выход: пустое хранилище."""

    def __init__(self) -> None:
        """Вход: нет; выход: открытые словари сдач, попыток и отчётов."""
        self._submissions = {}
        self._jobs = {}
        self._reports = {}
        self._closed = False

    @contextmanager
    def _transaction(self):
        """Вход: операции блока; выход: commit либо восстановление снимка при ошибке."""
        self._ensure_open()
        snapshot = (self._submissions.copy(), self._jobs.copy(), self._reports.copy())
        try:
            yield
        except BaseException:
            self._submissions, self._jobs, self._reports = snapshot
            raise

    def get_submission(self, submission_id: str) -> Submission | None:
        """Вход: ID; выход: исходная неизменяемая сдача либо None."""
        self._ensure_open()
        return self._submissions.get(submission_id)

    def get_job(self, job_id: str) -> AnalysisJob | None:
        """Вход: ID; выход: текущая попытка либо None."""
        self._ensure_open()
        return self._jobs.get(job_id)

    def get_job_by_key(self, idempotency_key: str) -> AnalysisJob | None:
        """Вход: ключ; выход: прежняя попытка либо None."""
        return next((job for job in self.list_jobs() if job.idempotency_key == idempotency_key), None)

    def list_jobs(self) -> list[AnalysisJob]:
        """Вход: нет; выход: новая коллекция попыток в порядке постановки."""
        self._ensure_open()
        return list(self._jobs.values())

    def get_report(self, job_id: str) -> AnalysisReport | None:
        """Вход: ID попытки; выход: сохранённый отчёт либо None."""
        self._ensure_open()
        return self._reports.get(job_id)

    def _put_submission(self, value: Submission) -> None:
        """Вход: проверенная новая сдача; выход: None, запись добавлена."""
        self._submissions[value.submission_id] = value

    def _put_job(self, job: AnalysisJob) -> None:
        """Вход: проверенная попытка; выход: None, состояние сохранено."""
        self._jobs[job.job_id] = job

    def _put_report(self, job_id: str, report: AnalysisReport) -> None:
        """Вход: ID и отчёт; выход: None либо ошибка повторного report_id."""
        if any(item.report_id == report.report_id for item in self._reports.values()):
            raise JobError("conflict", "ID отчёта уже существует")
        self._reports[job_id] = report

    def close(self) -> None:
        """Вход: нет; выход: None, дальнейшие обращения запрещены."""
        self._closed = True


class SQLiteJobRepository(_JobOperations):
    """История SQLite с одной транзакцией для результата и успешного статуса.

    Вход: путь к базе. Выход: открытый репозиторий, используемый одним владельцем.
    Соединение не передаётся в потоки и дочерние процессы.
    """

    def __init__(self, path: Path) -> None:
        """Вход: путь SQLite; выход: соединение и таблицы, существующие данные сохранены."""
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(path, isolation_level=None)
        self._closed = False
        self.connection.execute("PRAGMA foreign_keys = ON")
        self.connection.executescript("""
            CREATE TABLE IF NOT EXISTS submissions (
                submission_id TEXT PRIMARY KEY, content_hash TEXT NOT NULL,
                payload TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS jobs (
                job_id TEXT PRIMARY KEY,
                submission_id TEXT NOT NULL REFERENCES submissions(submission_id),
                idempotency_key TEXT NOT NULL UNIQUE,
                status TEXT NOT NULL CHECK (status IN
                    ('pending', 'running', 'succeeded', 'failed', 'cancelled')),
                payload TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS reports (
                job_id TEXT PRIMARY KEY REFERENCES jobs(job_id),
                report_id TEXT NOT NULL UNIQUE, payload TEXT NOT NULL
            );
        """)

    @contextmanager
    def _transaction(self):
        """Вход: операции блока; выход: COMMIT либо ROLLBACK с исходным исключением."""
        self._ensure_open()
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.connection.commit()
        except BaseException:
            self.connection.rollback()
            raise

    def get_submission(self, submission_id: str) -> Submission | None:
        """Вход: ID; выход: восстановленная исходная сдача либо None."""
        self._ensure_open()
        row = self.connection.execute(
            "SELECT payload FROM submissions WHERE submission_id = ?", (submission_id,),
        ).fetchone()
        return parse_submission(json.loads(row[0])) if row else None

    def get_job(self, job_id: str) -> AnalysisJob | None:
        """Вход: ID; выход: восстановленное состояние попытки либо None."""
        self._ensure_open()
        row = self.connection.execute("SELECT payload FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
        return _job_from_json(row[0]) if row else None

    def get_job_by_key(self, idempotency_key: str) -> AnalysisJob | None:
        """Вход: ключ; выход: прежняя попытка либо None."""
        self._ensure_open()
        row = self.connection.execute(
            "SELECT payload FROM jobs WHERE idempotency_key = ?", (idempotency_key,),
        ).fetchone()
        return _job_from_json(row[0]) if row else None

    def list_jobs(self) -> list[AnalysisJob]:
        """Вход: нет; выход: попытки в порядке первоначальной вставки."""
        self._ensure_open()
        rows = self.connection.execute("SELECT payload FROM jobs ORDER BY rowid")
        return [_job_from_json(row[0]) for row in rows]

    def get_report(self, job_id: str) -> AnalysisReport | None:
        """Вход: ID попытки; выход: сохранённый отчёт с вложенными моделями либо None."""
        self._ensure_open()
        row = self.connection.execute("SELECT payload FROM reports WHERE job_id = ?", (job_id,)).fetchone()
        return _report_from_json(row[0]) if row else None

    def _put_submission(self, value: Submission) -> None:
        """Вход: проверенная новая сдача; выход: None, строка в текущей транзакции."""
        self.connection.execute(
            "INSERT INTO submissions VALUES (?, ?, ?)",
            (value.submission_id, submission_hash(value), _json(asdict(value))),
        )

    def _put_job(self, job: AnalysisJob) -> None:
        """Вход: проверенная попытка; выход: None, INSERT/UPDATE без отдельного commit."""
        self.connection.execute("""
            INSERT INTO jobs(job_id, submission_id, idempotency_key, status, payload)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(job_id) DO UPDATE SET status = excluded.status, payload = excluded.payload
        """, (job.job_id, job.submission_id, job.idempotency_key, job.status, _json(job.to_dict())))

    def _put_report(self, job_id: str, report: AnalysisReport) -> None:
        """Вход: ID и проверенный отчёт; выход: None, INSERT без отдельного commit."""
        self.connection.execute(
            "INSERT INTO reports VALUES (?, ?, ?)", (job_id, report.report_id, _json(asdict(report))),
        )

    def close(self) -> None:
        """Вход: нет; выход: None, SQLite-соединение закрыто; повторный close допустим."""
        if not self._closed:
            self.connection.close()
            self._closed = True
