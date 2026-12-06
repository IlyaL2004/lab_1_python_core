"""Создать фиксированные искусственные сдачи и пакет из двадцати заданий."""

import json
from pathlib import Path


def main() -> None:
    """Вход: нет; выход: None, UTF-8 файлы data/lab3 с демонстрационными данными."""
    directory = Path(__file__).resolve().parents[1] / "data" / "lab3"
    directory.mkdir(parents=True, exist_ok=True)
    documents, jobs = [], []
    for number in range(20):
        identifier = f"lab3-{number + 1:03d}"
        documents.append({
            "schema_version": 1, "submission_id": identifier, "student_id": f"student-{number + 1:03d}",
            "assignment_id": "sum-squares", "submitted_at": "2026-11-01T10:00:00+03:00",
            "text": "Функция суммирует квадраты положительных элементов.",
            "code": (f"def solve_{number}(values):\n    result = 0\n    for value in values:\n"
                     "        if value > 0:\n            result += value * value\n    return result\n"),
            "template_id": None,
            "ai_declaration": {"used": False, "tool": None, "purpose": None, "verified_by_student": True},
        })
        jobs.append({"submission_id": identifier, "analyzer_id": "length",
                     "idempotency_key": f"demo-{number + 1:03d}", "behavior": "delay", "delay_seconds": 0.05})
    with (directory / "submissions.jsonl").open("w", encoding="utf-8", newline="\n") as stream:
        for document in documents:
            stream.write(json.dumps(document, ensure_ascii=False, allow_nan=False) + "\n")
    for name, value in (("jobs.json", jobs), ("assignments.json", [
        {"assignment_id": "sum-squares", "allowed_template": "", "requirements": ["Сумма квадратов положительных элементов"]},
    ])):
        (directory / name).write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"submissions": len(documents), "jobs": len(jobs)}))


if __name__ == "__main__":
    main()
