# Лабораторные работы 1–4 — Python Core

ЛР4 продолжает приём и анализ ЛР1, token/AST-сравнение ЛР2 и очередь с SQLite из ЛР3. Надёжное выполнение и восстановление дополнены ручным разбором: преподаватель сохраняет отдельное решение, студент получает свой отчёт и публичную обратную связь. Третий этап начинает этап Б задания. Выбран основной Python Core, без углублённого уровня. Версия пакета пока остаётся 1.2.0.

Интерфейсы прежних лабораторных доступны в том же пакете `school_lab`. Полные инструкции ЛР1–3 сохранены в [docs/lab3/README.md](docs/lab3/README.md), результаты — в [docs/lab3/REPORT.md](docs/lab3/REPORT.md). Текущие входы и выходы описаны в [docs/API.md](docs/API.md), таблицы и переходы — в [docs/DATA_MODEL.md](docs/DATA_MODEL.md), результаты этапа — в [REPORT.md](REPORT.md).

## Установка

Нужен Python 3.12 или новее. Команды выполняются из корня проекта в Git Bash. Если окружение уже создано, первую команду можно пропустить.

```bash
python -m venv .venv
./.venv/Scripts/python.exe -m pip install -e ".[dev]" -e ./plugins/declaration -e ./plugins/failing
./.venv/Scripts/python.exe -X utf8 -m school_lab.cli --help
```

Прикладной код использует стандартную библиотеку Python; `pytest` нужен для тестов. `school-declaration-plugin` сохраняет внешний анализатор ЛР1. `school-failing-plugin` добавляет два доверенных учебных анализатора для проверки отказов: `faulty-permanent` и `faulty-transient`.

## Надёжный запуск

В [data/lab4](data/lab4/README.md) находятся четыре искусственные сдачи с AI-декларациями, описание задания, пакет запросов и retry-конфигурация. `scripts/build_lab4_data.py` воспроизводит эти входные файлы и перезаписывает их.

```bash
./.venv/Scripts/python.exe -X utf8 -m school_lab.cli submit data/lab4/submissions.jsonl --db results/lab4/stage3/demo.sqlite3
./.venv/Scripts/python.exe -X utf8 -m school_lab.cli run --db results/lab4/stage3/demo.sqlite3 --assignments data/lab4/assignments.json --batch data/lab4/jobs.json --config data/lab4/retry.json --plugins
./.venv/Scripts/python.exe -X utf8 -m school_lab.cli status --db results/lab4/stage3/demo.sqlite3
```

`submit` сохраняет сдачи прежним способом. `run` использует их ID, создаёт задания и дожидается завершения очереди. В JSON результата находятся `jobs`, `rejected`, `peak_running` и `diagnostics`. Отдельное задание содержит ID, статус, безопасный код ошибки, число исполнений и ID отчёта при успехе.

Ожидаемый результат демонстрационного пакета:

| Работа | Анализатор | Итог | Исполнений |
|---|---|---|---:|
| `release-001` | `length` | `succeeded`, отчёт сохранён | 1 |
| `release-002` | `faulty-permanent` | `failed`, `adapter_error` | 1 |
| `release-003` | `faulty-transient` | `failed`, `dependency_unavailable` | 3 |
| `release-004` | `length` | `failed`, `invalid_source` | 1 |

Код завершения этой команды `run` — **1**: три отказа предусмотрены демонстрацией. Код **0** означает успешное завершение всех принятых заданий, **2** — ошибку запуска, входа, конфигурации или хранилища. Неверные аргументы командной строки показывает `argparse` с кодом 2.

Скопируйте `job_id` успешной работы из JSON и прочитайте прежними командами:

```bash
./.venv/Scripts/python.exe -X utf8 -m school_lab.cli status JOB_ID --db results/lab4/stage3/demo.sqlite3
./.venv/Scripts/python.exe -X utf8 -m school_lab.cli report JOB_ID --db results/lab4/stage3/demo.sqlite3
```

Вместо `JOB_ID` подставляется настоящий идентификатор. Повтор `run` с теми же ключами возвращает прежние задания без новых исполнений. Для нового анализа нужен новый `idempotency_key`; исходную сдачу можно использовать ту же. Если занятый ключ связан с другой сдачей, анализатором или контекстом, запрос отклоняется с `conflict`.

Для одиночного запуска:

```bash
./.venv/Scripts/python.exe -X utf8 -m school_lab.cli run --db results/lab4/stage3/demo.sqlite3 --assignments data/lab4/assignments.json --submission release-001 --analyzer length --idempotency-key length-example-1 --config data/lab4/retry.json
```

## Повторы и история

`RetryPolicy` задаёт максимальное число исполнений, начальную задержку, её предел и jitter. `data/lab4/retry.json` содержит `max_attempts=3`, `base_delay_seconds=0.05`, `max_delay_seconds=1.0`, `jitter_seconds=0.02`, `seed=42`, `concurrency_limit=3`, `queue_limit=20`. Если файл `--config` не указан, значения те же, кроме `jitter_seconds=0.0`.

Задержка после временного отказа растёт вдвое до заданного предела. Jitter вычисляется из seed, ключа задания и номера исполнения, поэтому порядок работы очереди не меняет генерацию случайной добавки. Сохраняются выбранная политика, число исполнений и UTC-срок следующего запуска. `max_attempts` включает первое исполнение: значение 3 разрешает не более двух повторов.

`TimeoutError`, `ConnectionError` и перечисленные временные ошибки ОС допускают повтор. `SyntaxError`, неверная схема, некорректный отчёт и обычная ошибка анализатора постоянны. Классификация использует типы исключений. Явная обёртка загрузчика плагина не скрывает временную причину; неявный контекст и циклические цепочки не превращают постоянную ошибку во временную.

Один job имеет несколько записей `execution_attempts`, но не более одного канонического отчёта. Отчёт, успешное исполнение, событие и итоговый статус записываются одной транзакцией. Повторная запись равного содержимого возвращает тот же отчёт; другое содержимое вызывает конфликт. Подтверждение `acknowledged` сохраняется отдельно и повторяется безопасно.

Поля события: `correlation_id`, `job_id`, `attempt_no`, `status`, `duration_ms`, `error_code`, `analyzer_version`. Диагностика в результате `run` суммирует статусы, исполнения, повторы и их длительности. Исходник, сырой текст исключения и traceback в журнал не попадают; Python-вывод и warnings плагина подавляются в дочернем процессе. Сам файл SQLite содержит сдачи и отчёты и не является обезличенным.

## Остановка и восстановление

`recover` читает сохранённые задания надёжного режима. Запускайте его после завершения прежнего владельца базы: межпроцессной блокировки нет. Команда использует сохранённые сдачи, контексты и настройки, поэтому повторно передавать `--batch`, `--assignments` или `--plugins` не нужно.

```bash
./.venv/Scripts/python.exe -X utf8 -m school_lab.cli recover --db results/lab4/stage3/demo.sqlite3 --config data/lab4/retry.json
```

У смешанного пакета остаются три ожидаемых отказа, поэтому `recover` для такой базы вернёт код 1. Завершённые `failed` и `cancelled` не запускаются заново; сохранённый успех подтверждается без повторного анализа. Незавершённые задания подаются в очередь с прежними ограничениями. Политика, seed, число использованных исполнений и срок следующего запуска не обнуляются. `--config` задаёт лимиты нового исполнителя, но не заменяет сохранённую retry-политику job.

Для воспроизводимой остановки есть два значения `--crash-point`. Перед каждым примером используется отдельный файл базы. При повторной демонстрации выберите новый файл либо новый `idempotency_key`: уже известный ключ не запускает анализ снова.

```bash
./.venv/Scripts/python.exe -X utf8 -m school_lab.cli submit data/lab4/submissions.jsonl --db results/lab4/stage3/before-save.sqlite3
./.venv/Scripts/python.exe -X utf8 -m school_lab.cli run --db results/lab4/stage3/before-save.sqlite3 --assignments data/lab4/assignments.json --submission release-001 --idempotency-key crash-before --config data/lab4/retry.json --crash-point before_save
echo $?
./.venv/Scripts/python.exe -X utf8 -m school_lab.cli recover --db results/lab4/stage3/before-save.sqlite3
./.venv/Scripts/python.exe -X utf8 -m school_lab.cli recover --db results/lab4/stage3/before-save.sqlite3
```

`run` намеренно завершает процесс с кодом **86**, без итогового JSON. Это ожидаемая учебная остановка после вычисления, но до сохранения. `recover` сохраняет первую попытку как `interrupted`, учитывает её в бюджете и запускает вторую. При настройках примера итог — два исполнения и один канонический отчёт. Повтор `recover` не добавляет исполнений и не меняет отчёт.

```bash
./.venv/Scripts/python.exe -X utf8 -m school_lab.cli submit data/lab4/submissions.jsonl --db results/lab4/stage3/after-save.sqlite3
./.venv/Scripts/python.exe -X utf8 -m school_lab.cli run --db results/lab4/stage3/after-save.sqlite3 --assignments data/lab4/assignments.json --submission release-001 --idempotency-key crash-after --config data/lab4/retry.json --crash-point after_save
echo $?
./.venv/Scripts/python.exe -X utf8 -m school_lab.cli recover --db results/lab4/stage3/after-save.sqlite3
```

Здесь код 86 возникает после атомарного сохранения, но до ACK. Отчёт уже существует, поэтому восстановление лишь подтверждает его. Итог — одно исполнение и один прежний отчёт. Успешные вызовы `recover` для обеих отдельных демонстрационных баз возвращают код 0.

Если остановка произошла после записи постоянной ошибки, новый анализ не выполняется: job завершается с сохранённой причиной. Записанная отмена также сохраняется. При исчерпанном бюджете прерванный job получает `retry_exhausted`; новый запуск CLI не даёт дополнительные попытки.

## Диагностика

```bash
./.venv/Scripts/python.exe -X utf8 -m school_lab.cli diagnostics --db results/lab4/stage3/demo.sqlite3 --output results/lab4/stage3/demo-diagnostics.json
./.venv/Scripts/python.exe -X utf8 -m school_lab.cli events --db results/lab4/stage3/demo.sqlite3 --output results/lab4/stage3/demo-events.jsonl
```

Обе команды выводят JSON в stdout. `diagnostics --output` дополнительно сохраняет JSON-сводку, `events --output` — JSONL с одним событием на строку. Сводка содержит статусы, число исполнений и повторов, длительности, завершённые и подтверждённые ID, проблемные события. `duration_ms` не включает очередь и backoff и не является полным wall time CLI.

Путь экспорта не может совпадать с файлом SQLite, его `-wal`, `-shm`, `-journal` или существующей жёсткой ссылкой на них. Так сохранение диагностики не повреждает свою базу. Неизвестная база отклоняется без создания пустого файла.

## Решение преподавателя и обратная связь

В результате `run` у успешной работы есть `job_id` и `report_id`. Для чтения самого отчёта команда `report` принимает `job_id`; команды ручного разбора используют `report_id`. В примере ниже замените `REPORT_ID` настоящим `report_id` работы `release-001`, а `JOB_ID` — её `job_id`.

```bash
./.venv/Scripts/python.exe -X utf8 -m school_lab.cli report JOB_ID --db results/lab4/stage3/demo.sqlite3
./.venv/Scripts/python.exe -X utf8 -m school_lab.cli decisions --db results/lab4/stage3/demo.sqlite3 --report-id REPORT_ID
./.venv/Scripts/python.exe -X utf8 -m school_lab.cli decision --db results/lab4/stage3/demo.sqlite3 --report-id REPORT_ID --teacher-id teacher-1 --outcome needs_clarification --rationale "Объясните генераторное выражение на защите"
./.venv/Scripts/python.exe -X utf8 -m school_lab.cli decision --db results/lab4/stage3/demo.sqlite3 --report-id REPORT_ID --teacher-id teacher-2 --outcome no_issue --rationale "Пояснение проверено"
./.venv/Scripts/python.exe -X utf8 -m school_lab.cli decisions --db results/lab4/stage3/demo.sqlite3 --report-id REPORT_ID
./.venv/Scripts/python.exe -X utf8 -m school_lab.cli feedback --db results/lab4/stage3/demo.sqlite3 --report-id REPORT_ID --student-id demo-student-001
```

До первого ручного решения `decisions` возвращает пустой список. После двух команд `decision` в истории находятся две отдельные записи с разными `decision_id`: второе решение не заменяет первое. Каждый успешный повтор команды `decision` добавляет новую запись. Отчёт анализатора и история его исполнения остаются прежними.

`outcome` выбирает человек: `no_issue`, `needs_clarification` или `policy_violation`. Для `policy_violation` нужно собственное непустое `--rationale`; пробелы не считаются пояснением. Значение `score` не выбирает исход и не создаёт пояснение автоматически. Анализатор вообще не записывает `TeacherDecision`.

`feedback` возвращает `report` и список `feedback` с полями `outcome`, `rationale`, `created_at`. `teacher_id` в студенческую обратную связь не входит. Для чужого `student_id` и отсутствующего отчёта возвращается одинаковый `not_found`. Все введённые пояснения считаются публичной обратной связью владельцу работы.

Это локальный учебный CLI: `teacher_id` и `student_id` вводятся пользователем и не подтверждают его личность. Доступ к программе и SQLite-файлу предполагается доверенным. Проверка принадлежности в `feedback` не заменяет аутентификацию.

## Связь с прежними лабораторными

| Возможность | Команды или интерфейсы |
|---|---|
| Приём и анализ ЛР1 | `import`, `analyze path`, внешний `external-declaration` |
| Сходство и оценка ЛР2 | `compare`, `evaluate`, `benchmark` |
| Очередь и история ЛР3 | `submit`, `analyze --db`, `status`, `report`, `jobs-benchmark` |
| Надёжное выполнение ЛР4 | `run`, `recover`, `diagnostics`, `events`, `ReliableExecutor`, `ReliableRepository` |
| Ручной разбор ЛР4 | `decision`, `decisions`, `feedback`, `TeacherDecision`, `ReviewService` |

`run` наследует ограничения очереди и работников, тайм-аут и очистку процессов из ЛР3. Прежний `analyze --db` сохраняет своё поведение для обычных заданий, но не прерывает незавершённые задания надёжного режима: для них используется `recover`. Восстановление затрагивает только зарегистрированные надёжные jobs. Подробные примеры прежних команд находятся в [инструкции ЛР1–3](docs/lab3/README.md).

## Проверка

```bash
./.venv/Scripts/python.exe -B -X utf8 -m pytest -q -p no:cacheprovider
./.venv/Scripts/python.exe -B -X utf8 scripts/verify_lab4.py
```

Проверки включают существующие тесты ЛР1–3, повторы, обе точки crash, сохранённый бюджет и deadline, повторный ACK, отмену, постоянную ошибку и защищённый экспорт. Для ручного разбора проверяются отдельная история двух решений, обязательное пояснение, отсутствие автоматического решения и выдача своего отчёта. Сквозной сценарий запускает CLI отдельными процессами; новый протокол сохраняется в `results/lab4/stage3/verification.json`. `scripts/verify_lab4_stage1.py` и результаты `results/lab4/stage1` и `results/lab4/stage2` сохранены. Флаг `-p no:cacheprovider` отключает только кеш pytest, что удобно при ограниченных правах Windows.

## Ограничения и следующие этапы

На одну SQLite-базу допускается один владелец выполнения. Восстановление запускается явно командой `recover`, а не фоновым сервисом. Учебный `--crash-point` завершает дочерние анализаторы перед остановкой процесса; это не гарантия очистки ресурсов после любого внешнего завершения или сбоя ОС. Тайм-аут не доказывает, что внешнее действие плагина не произошло: идемпотентность гарантируется для сохранения отчёта в этой базе.

Этап А сохраняет обработку отказов и восстановление. В этапе Б уже доступен путь от сдачи с AI-декларацией до человеческого решения и обратной связи. Backup/restore, сборка wheel, чистая установка и независимое воспроизведение релиза будут добавлены в заключительном этапе.

Код сдачи анализируется как текст и не исполняется. Установленные Python-плагины — доверенный код, способный обращаться к ОС; подавление вывода не является песочницей. Не передавайте секреты в идентификаторах и конфигурации. Журнал и списки заданий читаются в память, поэтому история влияет на расход памяти. Сходство и сигналы анализаторов требуют ручного разбора и не доказывают нарушение или ИИ-авторство. Сведения об использовании ИИ находятся в `AI_USAGE.md`.
