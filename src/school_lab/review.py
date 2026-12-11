"""Решение преподавателя хранится отдельно от машинного отчёта."""

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING
from uuid import uuid4

from .errors import SubmissionError
from .job_models import JobError
from .parsing import require_string

if TYPE_CHECKING:
    from .reliability_repository import ReliableRepository

OUTCOMES = frozenset({"no_issue", "needs_clarification", "policy_violation"})


@dataclass(frozen=True, slots=True)
class TeacherDecision:
    """Вход: шесть полей человеческого решения; выход: неизменяемая запись."""

    decision_id: str
    report_id: str
    teacher_id: str
    outcome: str
    rationale: str
    created_at: str

    def to_dict(self) -> dict:
        """Вход: нет; выход: отдельный словарь всех полей решения."""
        return asdict(self)


class ReviewService:
    """Вход: репозиторий; выход: операции явного ручного разбора.

    ID пользователя задаётся локальной CLI-командой и не является аутентификацией.
    Все введённые rationale считаются публичной обратной связью своему студенту.
    """

    def __init__(self, repository: "ReliableRepository") -> None:
        """Вход: открытый репозиторий; выход: None, сохранена ссылка на хранилище."""
        self.repository = repository

    def add_decision(self, report_id: str, teacher_id: str,
                     outcome: str, rationale: str) -> TeacherDecision:
        """Вход: отчёт, преподаватель, outcome и пояснение; выход: новое решение.

        policy_violation требует собственного непустого rationale. Score отчёта
        не выбирает outcome и не заполняет пояснение вместо преподавателя.
        """
        try:
            require_string(report_id, "report_id")
            require_string(teacher_id, "teacher_id")
            require_string(outcome, "outcome")
            require_string(rationale, "rationale", nonempty=outcome == "policy_violation")
        except SubmissionError as exc:
            raise JobError("configuration_error", str(exc)) from exc
        if outcome not in OUTCOMES:
            raise JobError("configuration_error", "Неизвестный исход ручного разбора")
        decision = TeacherDecision(str(uuid4()), report_id, teacher_id, outcome, rationale,
                                   datetime.now(timezone.utc).isoformat())
        self.repository._insert_decision(decision)
        return decision

    def list_decisions(self, report_id: str) -> list[TeacherDecision]:
        """Вход: ID отчёта; выход: решения в порядке добавления."""
        return self.repository.list_decisions(report_id)

    def student_view(self, report_id: str, student_id: str) -> dict:
        """Вход: ID отчёта и студента; выход: свой отчёт и публичная история решений.

        Чужой и отсутствующий отчёт возвращают одинаковую ошибку not_found.
        teacher_id не включается в студенческую обратную связь.
        """
        report = self.repository.get_report_by_id(report_id)
        submission = self.repository.get_submission(report.submission_id) if report else None
        if submission is None or submission.student_id != student_id:
            raise JobError("not_found", "Отчёт не найден")
        feedback = [{"outcome": item.outcome, "rationale": item.rationale,
                     "created_at": item.created_at}
                    for item in self.repository.list_decisions(report_id)]
        return {"report": asdict(report), "feedback": feedback}
