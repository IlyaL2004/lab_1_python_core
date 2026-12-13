# Сборка и воспроизведение ЛР4

Для запуска нужен Python 3.12 или новее со стандартными `venv` и `pip`.
Для сборки в рабочем окружении дополнительно нужен установленный
`setuptools >= 68`. Установленные wheel не требуют сторонних runtime-библиотек.
Тесты исходников используют `pytest >= 8`.

`school-lab` имеет версию `1.3.0`, внешние пакеты — `1.0.0`.
`release-1.0` — имя релиза из задания; оно не заменяет версии Python-пакетов.
Теги сдачи `lab-4` и `release-1.0` оформляются отдельно: сборка и проверки их не создают.

## Сборка и автоматическая проверка

Из корня проекта в Git Bash:

```bash
./.venv/Scripts/python.exe -X utf8 scripts/build_release.py --output dist
./.venv/Scripts/python.exe -X utf8 scripts/check_release.py --dist dist --output results/lab4/stage4/release_check.json
```

Сборщик вызывает `pip wheel` для основного пакета и обоих плагинов с флагами
`--no-deps --no-build-isolation --no-index`. Он использует уже установленные
средства сборки, не скачивает зависимости и записывает три wheel вместе с
`dist/release_manifest.json`. В манифесте находятся версии, SHA-256 wheel,
хеши исходных модулей и среда сборки. Старые wheel других версий могут оставаться
в `dist`, но установка использует только три файла из текущего манифеста.

| Скрипт | Вход | Выход |
| --- | --- | --- |
| `build_release.py` | `--output`: каталог сборки | Три wheel, `release_manifest.json` и JSON манифеста в stdout |
| `check_release.py` | `--dist`: сборка; `--output`: путь протокола | Подробный JSON проверки и краткий JSON в stdout; ошибка при нарушении проверки |

Проверка создаёт временный venv вне исходного проекта без `system-site-packages`,
удаляет `PYTHONPATH` из окружения и запускает Python с `-I`. Три wheel
устанавливаются обычной установкой `pip --no-index`, без editable.
Пути импортированных модулей должны находиться в `site-packages` этого venv.
Временные конфигурации и данные копируются отдельно; команды работают из
другого рабочего каталога. После проверки временное окружение удаляется.

Проверяются `pip check`, справка CLI, реальные entry points, сохранённый сценарий
ЛР3 и сценарий ЛР4: смешанная очередь, конечное число повторов, повторный ключ,
обе точки crash, восстановление, история двух решений, обратная связь студента,
формат событий и backup/restore. Для ЛР4 используются точные копии четырёх
файлов из `data/lab4`; их SHA-256 сохраняются в протоколе.

Это автоматическая проверка установки. Полный набор тестов исходников запускается
отдельно; запуск другим студентом или преподавателем также оформляется отдельно.
Поле `human_reproduction = pending_separate_run` не подтверждает человеческий запуск.

## Независимый запуск другим человеком

Передайте проверяющему `dist`, `data/lab4`, README и документацию.
Попросите выполнить следующие команды на его компьютере или в отдельном чистом
окружении. В примере используется Git Bash в Windows. Путь `release` нужно
заменить на каталог полученного комплекта. Python в команде `python` должен
иметь версию не ниже 3.12.

```bash
release=/c/Users/ilyal/Desktop/python/lab_1_python_core_
work="$HOME/school-lab-release-check-$(date +%Y%m%d-%H%M%S)"
mkdir "$work"
python --version
python -m venv "$work/venv"
PY="$work/venv/Scripts/python.exe"
cd "$work"
"$PY" -I -X utf8 -m pip install --no-index \
  "$release/dist/school_lab-1.3.0-py3-none-any.whl" \
  "$release/dist/school_declaration_plugin-1.0.0-py3-none-any.whl" \
  "$release/dist/school_failing_plugin-1.0.0-py3-none-any.whl"
"$PY" -I -X utf8 -m pip check
"$PY" -I -X utf8 -c "import school_lab, failing_plugin; print(school_lab.__file__); print(failing_plugin.__file__)"
cp "$release/data/lab4/"*.json* .
cli() { "$PY" -I -X utf8 -m school_lab.cli "$@"; }
cli --help
cli submit submissions.jsonl --db demo.sqlite3
cli run --db demo.sqlite3 --assignments assignments.json --batch jobs.json --config retry.json --plugins > run.json
echo "run_exit=$?"
cat run.json
```

Ожидаются четыре принятые записи. В mixed batch первая работа успешно
обрабатывается, постоянная ошибка и неверный код заканчиваются после одной
попытки, временная недоступность — после трёх. Код завершения `run` равен `1`,
поскольку в демонстрации есть ожидаемые отказы; это не ошибка установки.
`0` означает успешные задания, `2` — ошибку входа/конфигурации команды.
Повтор той же команды с теми же ключами возвращает прежние задания.

### Отчёт и ручное решение

Следующие две команды читают идентификаторы успешной первой работы:

```bash
JOB=$("$PY" -I -X utf8 -c "import json; print(json.load(open('run.json', encoding='utf-8'))['jobs'][0]['job_id'])")
REPORT=$("$PY" -I -X utf8 -c "import json; print(json.load(open('run.json', encoding='utf-8'))['jobs'][0]['report_id'])")
cli report "$JOB" --db demo.sqlite3
cli decisions --db demo.sqlite3 --report-id "$REPORT"
cli decision --db demo.sqlite3 --report-id "$REPORT" --teacher-id teacher-1 --outcome needs_clarification --rationale "Объясните решение на защите"
cli decision --db demo.sqlite3 --report-id "$REPORT" --teacher-id teacher-2 --outcome no_issue --rationale "Пояснение проверено"
cli decisions --db demo.sqlite3 --report-id "$REPORT"
cli feedback --db demo.sqlite3 --report-id "$REPORT" --student-id demo-student-001
```

Перед вводом решения список пуст; после ввода сохраняются обе записи.
`policy_violation` требует непустого `--rationale`. Анализатор не выбирает
outcome и не пишет пояснение преподавателя. В учебном CLI роли задаются
идентификаторами; это не система аутентификации и разграничения доступа к файлу БД.

### Crash, восстановление и резервная копия

```bash
cli run --db demo.sqlite3 --assignments assignments.json --config retry.json --submission release-001 --analyzer length --idempotency-key crash-before --crash-point before_save
echo "crash_exit=$?"
cli recover --db demo.sqlite3 --config retry.json
cli run --db demo.sqlite3 --assignments assignments.json --config retry.json --submission release-001 --analyzer length --idempotency-key crash-after --crash-point after_save
echo "crash_exit=$?"
cli recover --db demo.sqlite3 --config retry.json
cli status --db demo.sqlite3
cli diagnostics --db demo.sqlite3 --output diagnostics.json
cli events --db demo.sqlite3 --output events.jsonl
cli backup --db demo.sqlite3 --output backup.sqlite3
cli restore --backup backup.sqlite3 --db restored.sqlite3
cli diagnostics --db restored.sqlite3
cli feedback --db restored.sqlite3 --report-id "$REPORT" --student-id demo-student-001
```

Управляемый crash завершает процесс с кодом `86`. До сохранения восстановление
завершает прерванную попытку и вычисляет результат снова. После сохранения
остаётся тот же канонический отчёт, повторное вычисление не требуется.
`recover` показывает всю историю; здесь его код `1` сохраняется из-за трёх
ожидаемых отказов исходной очереди. Проверяйте статус конкретного crash-job.

Одна БД имеет одного владельца конвейера: `run` и `recover` не запускаются
одновременно над одним файлом. Имена назначения backup/restore должны быть
новыми: существующий файл не перезаписывается. Нельзя назначать копии имена
служебных файлов источника с суффиксами `-wal`, `-shm`, `-journal`.
Команды используют SQLite Backup
API и проверяют целостность. В восстановленной БД доступны прежние задания,
отчёты, события и решения.

## Протокол человеческого запуска

Этот пункт остаётся открытым до фактического запуска другим человеком.
Сохраните, например, `results/lab4/stage4/human_reproduction.txt`, заполнив шаблон
по реальным результатам:

```text
Проверяющий (другой студент или преподаватель):
Дата и среда (ОС, Python):
Источник комплекта и SHA-256 трёх wheel:
Фактически выполненные команды:
Коды завершения и вывод / пути к приложенным журналам:
Установка вне исходников и пути импортов:
Mixed batch, повторы и две точки crash:
Ручные решения, feedback, backup/restore:
Обнаруженные проблемы и результат повторной проверки:
Итог проверяющего:
```

Не заменяйте этот протокол утверждением о том, что автоматические тесты прошли.
Релиз остаётся учебным прототипом: масштаб ограничен локальной SQLite и одним
владельцем конвейера, безопасное исполнение чужих программ не предоставляется,
отчёт анализатора содержит основания для ручного разбора, а не автоматическую санкцию.
