# Входные и выходные данные

ЛР4 добавляет надёжное выполнение, восстановление, диагностику, ручной разбор и резервное копирование к существующим интерфейсам ЛР1–3. Их полное описание сохранено в [lab3/API.md](lab3/API.md). `Submission`, `AnalysisContext`, `AnalysisReport` и `AnalysisJob` имеют прежние форматы; решение преподавателя хранится отдельной моделью `TeacherDecision`. Версия пакета — 1.3.0; `Submission.schema_version` — 1.

## Политика повторов и ошибки

| Класс или функция | Вход | Выход |
|---|---|---|
| `RetryPolicy(...)` | `max_attempts`: положительный int; `base_delay_seconds`, `max_delay_seconds`, `jitter_seconds`: конечные неотрицательные числа | Неизменяемая политика; неверные значения вызывают `ValueError` |
| `RetryPolicy.to_dict()` | Текущая политика | Новый словарь четырёх параметров |
| `RetryPolicy.delay(attempt_no, random_value)` | Номер завершившегося исполнения от 1; случайное число в [0, 1] | Задержка в секундах с backoff/jitter, не превышающая `max_delay_seconds` |
| `Failure(code, transient, message)` | Безопасный код, bool временности и пояснение | Неизменяемое описание ошибки |
| `classify_failure(error)` | Исключение анализа | `Failure`, выбранная по типу исключения |
| `RemoteAnalysisError(code, analyzer_version="unknown")` | Код из дочернего процесса и версия | Исключение с безопасной `failure` и `analyzer_version` |

Политика по умолчанию: три исполнения, начальная задержка 0,05 с, предел 1 с, jitter 0. Начальная задержка не может превышать предел. `max_attempts=3` означает первое исполнение и не более двух повторов.

`timeout` и `dependency_unavailable` временные. `invalid_source`, `invalid_submission`, `invalid_report`, `configuration_error`, `adapter_error` постоянные. Упаковка `AnalysisFailure` разворачивается только по явным `__cause__`: временная причина сохраняет свою категорию; циклы, неявный `__context__` и постоянные причины не допускают бесконечного обхода и не включают повтор по содержимому текста.

## Исполнитель и адаптер

| Класс или метод | Вход | Выход |
|---|---|---|
| `ReliableProcessAdapter()` | Без аргументов | Адаптер синхронного анализа в дочернем процессе `spawn` |
| `await adapter.run(submission, analyzer_id, context, options)` | Прежняя сдача, имя анализатора, контекст и `JobOptions` | `AnalysisReport` либо типизированная ошибка; процесс освобождается также при отмене |
| `adapter.version_for(submission_id, analyzer_id)` | ID сдачи и имя анализатора | Полученная версия анализатора либо `"unknown"` |
| `ReliableExecutor(repository, adapter=None, ...)` | `ReliableRepository`; необязательный адаптер; политика, seed и лимиты | Исполнитель с async-контекстом; работники запускаются при входе |
| `await executor.submit(submission_id, analyzer_id, context, idempotency_key, options, correlation_id=None)` | Запрос анализа и необязательный безопасный correlation ID | Новый либо прежний `AnalysisJob`; результат ещё не обязан быть готов |
| `await executor.resume()` | Без аргументов; прежний владелец БД остановлен, текущая очередь свободна | Список сохранённых надёжных jobs; ожидающие поданы в очередь, успех подтверждён без анализа |
| `await executor.join()` | Без аргументов | `None` после очереди либо ошибка хранилища/исключение тестового crash hook |
| `await executor.cancel(job_id)` | ID задания | Сохранённый терминальный `AnalysisJob`; процесс освобождается до возврата |
| `await executor.close()` | Без аргументов | `None` после остановки работников и очистки процессов |
| `executor.active_count`, `pending_count`, `peak_running` | Чтение свойств | Текущее число активных/ожидающих и максимум активных анализаторов |

Дополнительные аргументы конструктора: `policy=RetryPolicy()`, `seed=42`, `concurrency_limit=3`, `queue_limit=20`, `sleep=asyncio.sleep`, `random_factory=random.Random`, `crash_hook=None`. Подстановка сна и генератора нужна для управляемых тестов. Идентичные seed, ключ и номер исполнения дают ту же добавку jitter независимо от порядка работников. Явно заданный `crash_hook(point, job_id)` вызывается в точках `before_save` и `after_save`; без hook исполнитель не имитирует аварийную остановку.

`submit()` не ждёт анализа. Переполнение очереди вызывает `JobError("queue_full", ...)` до создания нового job. Старый ключ не создаёт ещё одно исполнение; изменение смысловой нагрузки под этим ключом вызывает `conflict`. Во время backoff job остаётся `running`; отмена прекращает ожидание без нового исполнения.

`resume()` требует запущенного свободного исполнителя: иначе возвращаются `executor_closed` либо `executor_busy`. Ожидающие задания подаются порциями до `queue_limit`; для окончательных статусов нужно дождаться `join()` и прочитать jobs из репозитория. Сохранённая политика, seed, использованный бюджет и UTC-срок следующего запуска имеют приоритет над новой политикой конструктора. Отменённые и завершённые неуспешные jobs повторно не анализируются.

Адаптер проверяет синтаксис Python через `ast.parse`, а саму программу сдачи не запускает. Python-вывод и warnings плагина подавляются; необработанное сообщение исключения не передаётся в родительский процесс. Это не песочница для недоверенного Python-плагина.

## SQLite-журнал

`ReliableRepository(path)` расширяет `SQLiteJobRepository`, использует его `with`/`close()` и прежние методы сдач и jobs. Вход конструктора — путь SQLite; выход — открытый репозиторий с дополнительными таблицами. Схема описана в [DATA_MODEL.md](DATA_MODEL.md).

| Метод | Вход | Выход |
|---|---|---|
| `create_reliable_job(submission_id, analyzer_id, context, key, options, policy, correlation_id)` | Запрос анализа, JSON-политика и correlation ID | `(AnalysisJob, created: bool)`; job и регистрация сохраняются атомарно |
| `register_job(job_id, policy, correlation_id)` | Существующий job и настройки | `None`; повтор равных настроек безопасен, другие настройки дают конфликт |
| `get_policy(job_id)` | ID задания | Новый словарь с `policy` и `correlation_id` либо `None` |
| `list_reliable_jobs()` | Без аргументов | Список зарегистрированных jobs в порядке постановки |
| `begin_attempt(job_id, analyzer_version)` | ID зарегистрированного `running` job и версия | Словарь новой записи исполнения `running` |
| `set_attempt_version(job_id, attempt_no, version)` | ID, номер и версия анализатора | `None`; версия активного исполнения уточняется |
| `list_attempts(job_id)` | ID задания | Список словарей исполнений по номеру |
| `finish_attempt(job_id, attempt_no, status, error_code, duration_ms, ...)` | Неуспешный статус, код, длительность; необязательные задержка и версия | `None`; исполнение и событие сохраняются одной транзакцией |
| `schedule_retry(job_id, attempt_no, delay_seconds)` | Ожидающий/активный job, исполнение `failed`/`interrupted` и конечная неотрицательная задержка | Словарь исполнения с UTC-сроком; повтор сохраняет первый назначенный срок |
| `save_result(job_id, attempt_no, report, duration_ms)` | ID, номер исполнения, отчёт и длительность | Канонический `AnalysisReport`; равный повтор возвращает прежний отчёт |
| `acknowledge(job_id)` | ID успешного задания с отчётом | `None`; идемпотентный ACK и событие |
| `is_acknowledged(job_id)` | ID задания | `bool`: подтверждён ли результат |
| `finish(job_id, status, error_code, error_message)` | `failed`/`cancelled`, код и непустое пояснение | Терминальный `AnalysisJob`; событие хранит только разрешённый код |
| `recover_unfinished()` | Без аргументов; прежний владелец БД остановлен | Словарь `resumed_job_ids`, `acknowledged_job_ids`; журнал подготовлен к продолжению |
| `list_events()` | Без аргументов | Список событий с семью публичными полями |
| `diagnostics()` | Без аргументов | Словарь статусов, длительностей, повторов, завершённых ID и проблемных событий |

`policy` содержит параметры `RetryPolicy` и seed. `correlation_id` — строка из 1–128 символов `[A-Za-z0-9_.:-]`. При повторе известного ключа используются исходные настройки. Длительности и задержки конечные и неотрицательные. В `finish()` репозиторий принимает непустой `error_message` вызывающего кода; надёжный исполнитель передаёт фиксированное безопасное описание. Произвольный текст прямого вызова репозиторий сам не обезличивает, но в события попадает только код.

Запись успеха проверяет прежний контракт отчёта и соответствие job. Отчёт, успешное исполнение, событие и статус сохраняются атомарно. Семантическое сравнение повторного результата исключает только `report_id` и `created_at`: одинаковое содержимое сохраняет прежние ID/дату, другое вызывает `JobError("conflict", ...)`. Для нового результата нужен `running` job с активной попыткой.

`recover_unfinished()` не запускает анализатор. Он завершает оставшиеся `running`-исполнения как `interrupted`, возвращает незавершённый внешний job в `pending` и подтверждает уже сохранённый успех. Записанная отмена завершает внешний job как `cancelled`. Завершённые исполнения и их причины не заменяются. Прежние jobs без регистрации в `reliable_jobs` не меняются. `ReliableExecutor.resume()` затем применяет бюджет и правила постоянных ошибок перед новым анализом.

`list_events()` возвращает `correlation_id`, `job_id`, `attempt_no`, `status`, `duration_ms`, `error_code`, `analyzer_version`. До получения версии допустимо `unknown`. `duration_ms` относится к отдельному исполнению и не включает очередь/backoff. `diagnostics()` суммирует эти длительности, но не измеряет полное wall time CLI. Чтение истории выполняется в память.

## Ручной разбор

| Класс или метод | Вход | Выход |
|---|---|---|
| `TeacherDecision(...)` | `decision_id`, `report_id`, `teacher_id`, `outcome`, `rationale`, `created_at` | Неизменяемая запись решения; проверку пользовательского ввода выполняет `ReviewService` |
| `decision.to_dict()` | Без аргументов | Новый словарь шести полей |
| `ReviewService(repository)` | Открытый `ReliableRepository` | Сервис явного ручного разбора |
| `service.add_decision(report_id, teacher_id, outcome, rationale)` | Существующий отчёт, преподаватель, допустимый исход и пояснение | Новый сохранённый `TeacherDecision` с UUID и временем UTC |
| `service.list_decisions(report_id)` | ID существующего отчёта | Список решений в порядке добавления |
| `service.student_view(report_id, student_id)` | ID отчёта и владельца сдачи | `{"report": ..., "feedback": [...]}`; чужой или отсутствующий отчёт — `JobError("not_found", ...)` |
| `repository.get_report_by_id(report_id)` | ID отчёта, а не job | `AnalysisReport` либо `None` |
| `repository.add_decision(...)` | Те же четыре поля, что у сервиса | Новое решение через `ReviewService` |
| `repository.list_decisions(report_id)` | ID существующего отчёта | Все решения без перезаписи истории; отсутствующий отчёт — `not_found` |
| `repository.student_view(report_id, student_id)` | ID отчёта и студента | Тот же проверенный ответ, что у сервиса |

`report_id`, `teacher_id` и `outcome` должны быть непустыми строками. Допустимые исходы: `no_issue`, `needs_clarification`, `policy_violation`. `rationale` должен быть строкой; для `policy_violation` обязательна хотя бы одна непробельная позиция. Ошибки полей дают `configuration_error`, неизвестный отчёт — `not_found`. Каждый успешный вызов добавляет новое решение, включая повтор одинаковых аргументов.

Анализатор не вызывает сервис решений; `score` не выбирает исход и не заполняет пояснение. Исходный отчёт остаётся неизменным. Студенческая история включает только `outcome`, `rationale`, `created_at`, без `teacher_id`; все пояснения считаются публичными для владельца работы. Проверка `student_id` — учебная проверка принадлежности, а не аутентификация локального пользователя.

## CLI выполнения, восстановления и ручного разбора

| Команда или функция | Вход | Выход |
|---|---|---|
| `run --db PATH --assignments PATH --batch PATH [--config PATH] [--plugins]` | База с принятыми сдачами, задания, пакет и настройки | JSON `jobs`, `rejected`, `peak_running`, `diagnostics`; код 0/1/2 |
| `run --db PATH --assignments PATH --submission ID --idempotency-key KEY [--analyzer NAME]` | Один запрос по существующей сдаче | Тот же формат результата |
| `run ... --crash-point before_save` | Обычный запрос и явная учебная точка остановки | Завершение процесса с кодом 86 после вычисления до сохранения; итогового JSON нет |
| `run ... --crash-point after_save` | Обычный запрос и явная учебная точка остановки | Завершение с кодом 86 после сохранения до ACK; отчёт уже находится в БД |
| `recover --db PATH [--config PATH]` | База с журналом надёжных jobs; необязательные лимиты нового исполнителя | Итоговые `jobs`, `rejected`, `peak_running`, `diagnostics`; код 0/1/2 |
| `diagnostics --db PATH [--output PATH]` | Существующая база, необязательный путь экспорта | JSON-сводка в stdout и при заданном пути в файле |
| `events --db PATH [--output PATH]` | Существующая база, необязательный путь экспорта | JSON `{"events": [...]}` в stdout; при экспорте файл JSONL |
| `decision --db PATH --report-id ID --teacher-id ID --outcome VALUE [--rationale TEXT]` | Поля явного решения преподавателя | JSON шести полей нового решения; код 0 при сохранении |
| `decisions --db PATH --report-id ID` | ID существующего отчёта | JSON `{"decisions": [...]}` в порядке добавления; до ручного разбора список пуст |
| `feedback --db PATH --report-id ID --student-id ID` | ID отчёта и владельца работы | JSON `report` и публичной `feedback`; код 2 и `not_found` для чужого/отсутствующего отчёта |
| `backup --db PATH --output PATH` | Существующая база и новый файл назначения | JSON `source`, `destination`, `integrity="ok"`; код 0 при успехе |
| `restore --backup PATH --db PATH` | Существующая резервная копия и новый путь базы | Тот же формат результата; существующая база не заменяется |
| `load_settings(path)` | Необязательный путь JSON-конфигурации | Словарь `policy`, `seed`, `concurrency_limit`, `queue_limit` |
| `await reliability_cli.execute(args, repository)` | Аргументы `run`/`recover` и открытый репозиторий | Словарь итогов после исполнения и очистки ресурсов |
| `run_reliability_command(args)` | Разобранные аргументы | Код завершения и JSON stdout либо безопасный код ошибки stderr |
| `scripts/build_lab4_data.py` | Без аргументов | Перезаписанные входные файлы `data/lab4` |
| `scripts/verify_lab4_stage1.py` | Установленные пакеты; `--output`: папка протокола, по умолчанию `results/lab4/stage1` | `verification.json` в выбранной папке и сводка проверки |
| `scripts/verify_lab4.py` | Установленные пакеты; `--output`: папка протокола, по умолчанию `results/lab4/stage4` | `verification.json` со смешанным пакетом, двумя crash-сценариями, экспортом, решениями, обратной связью и backup/restore |

`run` использует формат пакета ЛР3: обязательные `submission_id`, `analyzer_id`, `idempotency_key`; необязательные `config_version`, `timeout_seconds`, `behavior`, `delay_seconds`, `cpu_iterations`. Настройки записи имеют приоритет над аргументами запуска. `--plugins` разрешает установленный внешний пакет. `--batch` не совмещается с одиночными ID и `--analyzer`.

Сохраняются параметры `--timeout`, `--behavior`, `--delay`, `--cpu-iterations`, `--config-version`. Ограничения очереди и повторов читаются из `--config`; неизвестные поля отклоняются. `seed` должен быть int, оба лимита — положительными int. Код 0 означает успех всех jobs; 1 — отказы отдельных запросов или jobs; 2 — ошибку запуска, конфигурации либо хранилища.

`recover` использует сохранённые сдачи, контексты, параметры анализа и признак подключения плагинов. Новые `--assignments`, `--batch` и `--plugins` для него не требуются. `--config` не обнуляет retry-бюджет и срок ожидающего задания. Для базы с уже завершёнными неуспешными jobs итоговый код `recover` равен 1, хотя повторного анализа этих jobs нет.

`diagnostics` и `events` возвращают код 0 при успешном чтении независимо от наличия неуспешных jobs. Путь `--output` не может указывать на саму базу, её `-wal`, `-shm`, `-journal` или существующую жёсткую ссылку на них. Иначе возвращается `configuration_error`. При отсутствии БД выводится `source_unavailable`, новый файл базы не создаётся.

Чтение результата выполняют прежние `status` и `report`, приём сдач — прежний `submit`. `analyze --db` отклоняется, если в БД остались незавершённые задания надёжного режима, и предлагает `recover`. `report` принимает `job_id`, а `decision`, `decisions`, `feedback` — `report_id` из результата успешного анализа. При отсутствии `--rationale` используется пустая строка, что запрещено для `policy_violation`. Неизвестная база не создаётся командами ручного разбора.

## Резервное копирование и релиз

| Функция или скрипт | Вход | Выход |
|---|---|---|
| `backup_database(source, destination)` | Путь существующей SQLite-базы и новый путь назначения | Словарь абсолютных путей `source`, `destination` и `integrity="ok"`; файл согласованной копии |
| `build_release(output_dir)` | Каталог сборки | Три wheel и `release_manifest.json`; возвращается словарь манифеста |
| `file_hash(path)` | Файл | SHA-256; чтение блоками по 64 КиБ |
| `wheel_identity(path)` | Wheel | Кортеж `(distribution_name, version)` из METADATA |
| `check_release(dist, output)` | Каталог wheel с манифестом и путь протокола | Словарь проверки чистой установки и JSON-файл; ошибка при нарушении проверки |
| `scripts/build_release.py` | `--output`, по умолчанию `dist` | JSON манифеста в stdout и файлы сборки |
| `scripts/check_release.py` | `--dist`, по умолчанию `dist`; `--output`, по умолчанию `results/lab4/stage4/release_check.json` | Краткий JSON stdout и подробный протокол установки |
| `scripts/measure_lab4.py` | `--repeats` от 3, по умолчанию 3; `--output`, по умолчанию `results/lab4/stage4/failure_measurements.json` | Время каждого запуска, throughput, статусы, повторы, медианы, параметры и среда |

`backup_database()` читает источник в режиме `mode=ro`, использует SQLite Backup API и проверяет копию через `PRAGMA quick_check`. Подтверждённые записи из WAL входят в снимок. Назначение создаётся исключительно как новый файл: совпадение с источником и существующее назначение вызывают `FileExistsError`. Пути служебных файлов источника (`-wal`, `-shm`, `-journal`) отклоняются. При сбое удаляется только созданный незавершённый файл копии. `restore` вызывает ту же функцию с копией в качестве источника; автоматической замены рабочей базы нет.

Сборка использует установленный `setuptools`, без скачивания зависимостей. `check_release()` проверяет имена, версии и хеши wheel, устанавливает их без editable в изолированный venv вне исходников и запускает оба плагина и сценарии CLI. В протоколе `human_reproduction="pending_separate_run"`: автоматическая проверка не подтверждает обязательный запуск другим человеком. Инструкция и шаблон протокола — в [REPRODUCIBILITY.md](REPRODUCIBILITY.md).

## Ошибающийся плагин

Пакет `school-failing-plugin` версии 1.0.0 объявляет два entry point группы `school_lab.analyzers`. Фабрики используют прежний контракт `plugin_api_version = 1`. Основной загрузчик ЛР1 остаётся общим; работа с плагином включается только через `--plugins` или `JobOptions(plugins=True)`.

| Класс | Вход анализа | Выход |
|---|---|---|
| `PermanentFailureAnalyzer` | `Submission`, `AnalysisContext` | Управляемый `RuntimeError`, классифицируемый как permanent |
| `TransientFailureAnalyzer` | `Submission`, `AnalysisContext` | Управляемый `ConnectionError`, классифицируемый как transient |

Плагин демонстрирует сбои без обращения к сети и не изменяет входную сдачу. Это учебная зависимость для смешанного пакета и контрактных тестов. Полный контракт и подключение отдельного пакета описаны в [PLUGIN_API.md](PLUGIN_API.md).
