"""Воспроизвести искусственные сдачи и конфигурацию демонстрации ЛР4."""

import json
from pathlib import Path


def main() -> None:
    """Вход: нет; выход: файлы data/lab4, счётчики в stdout."""
    directory = Path(__file__).resolve().parents[1] / "data/lab4"
    directory.mkdir(parents=True, exist_ok=True)
    submissions = []
    for number in range(1, 5):
        submissions.append({
            "schema_version": 1, "submission_id": f"release-{number:03d}",
            "student_id": f"demo-student-{number:03d}", "assignment_id": "sum-positive",
            "submitted_at": "2026-12-07T10:00:00+03:00", "template_id": None,
            "text": "Суммирую положительные элементы последовательности.",
            "code": "def solve(values):\n    return sum(value for value in values if value > 0)\n",
            "ai_declaration": {"used": True, "tool": "Учебный ассистент",
                               "purpose": "Объяснение генераторного выражения", "verified_by_student": True},
        })
    submissions[-1]["code"] = "def broken(:\n"
    with (directory / "submissions.jsonl").open("w", encoding="utf-8", newline="\n") as stream:
        for value in submissions:
            stream.write(json.dumps(value, ensure_ascii=False) + "\n")
    documents = {
        "assignments.json": [{"assignment_id": "sum-positive", "allowed_template": "",
                              "requirements": ["Объяснение алгоритма", "Корректная обработка положительных элементов"]}],
        "retry.json": {"max_attempts": 3, "base_delay_seconds": 0.05, "max_delay_seconds": 1.0,
                       "jitter_seconds": 0.02, "seed": 42, "concurrency_limit": 3, "queue_limit": 20},
        "jobs.json": [{"submission_id": f"release-{number:03d}", "analyzer_id": analyzer,
                       "idempotency_key": f"release-demo-{number}"}
                      for number, analyzer in enumerate(("length", "faulty-permanent", "faulty-transient", "length"), start=1)],
    }
    for name, value in documents.items():
        (directory / name).write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    print(json.dumps({"submissions": 4, "jobs": 4}))


if __name__ == "__main__":
    main()
